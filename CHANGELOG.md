# Changelog

TIDE has not cut a release yet. What follows is the running account of what has
been built, moved here from the README, where it had accreted a paragraph at a
time until the front door was mostly status.

`docs/ROADMAP.md` is the forward view and `docs/DECISIONS.md` records why things
are the way they are, with dates.

## Unreleased — metadata v0.1

Metadata v0.1 is an executable experimental contract. Breaking authoring changes
require a new `schema_version`; stable 1.0 compatibility is not yet promised.

### Compiler and headless runtime

**An action's handler can write other records.** A handler that takes a fourth argument, `records`, may `create`, `update` and `get` OTHER records -- each write the person's own save: their permissions, the target's locks, defaults, generated values, validations, warning gate and audit. The row's own commit and every write its handler made share one unit of work, so a refused write, a handler that fails after writing or a stale record rolls the whole row back, records and trail alike; over a selection each row keeps or loses only its own. `RecordsService.unit_of_work()` is the first production user of the repository's transaction scope: trail events that cannot join the transaction wait for it to commit, saves inside it attach no files, and on SQLite a sequence claimed inside it joins it (a second connection used to wait on the unit it served, or on an in-memory database commit it early). A three-argument handler keeps its old path. Invoicing gains a customer **Draft invoice** action, also over a selection.

**An action can run over a selection of rows.** `selection: multiple` offers an action on the browse as well as the record -- XAF's `RequireMultipleObjects` -- and runs the same action once per selected row: the same handler, `enabled_when`, locks, validations and audit, each row its own commit, answered row by row as a mass update is. A row the action does not apply to is refused by name while the others run. Its parameters are asked once for the set. REST gets `POST {resource}/_actions/{name}` (`{targets, parameters}`; an idempotent action's one key yields a key per row, so a retried request replays what already ran), the browse manifest lists `selection_actions`, the Web browse offers each beside **Change…** and the terminal beside **Mass update**, both reporting every refused row and offering **Run anyway** to the ones only warnings refused. MCP abstains. `confirm:` gives an action the question a form asks before it runs -- on the record and over a selection. Invoicing posts a selection of drafts, and asks before it voids.

**A validation may be answered by Python, as the documentation always said.** A validation's `handler: sales.validation.validate_customer_credit` was compiled and checked to name a function, and nothing ran it. It now runs: `runtime.py` registers it with `records.register_validation`, the server will not start without it, and it is handed the save hook's `SaveEvent` -- a copy of the record, so it changes nothing -- and answers whether the rule holds. Its `when`, `message`, `fields` and `severity` work as an `assert`'s do; a line entity's is asked once per line. A validation answers by `assert` or by `handler`, not both (`TIDE222`). A validation's `run:` list, accepted and read by nothing, is refused; invoicing's two are gone.

**What no declaration says is a Python save hook, held to its record.** `on_save: actions.number_invoice_lines` names one function that every save of the entity calls -- XAF's `OnSaving` -- registered in `runtime.py` with `records.register_save_hook`, and the server will not start while a declared hook is unregistered. It is handed a `SaveEvent`: the record as the save holds it, its own lines included, to change in place; the record as stored; who is saving; and `read`, which answers another record as stored. Nothing in it writes, so it changes its record and its lines and nothing else. It runs on every door after the change rules, and what it writes is typed, checked against the person's grants and locks, and validated with the rest of the save. Invoicing numbers a draft's lines 1, 2, 3 with it, so a removed line leaves no gap. A line entity declares no hook of its own: it is saved with its owner (`TIDE312`).

**What changes when a field does is declared once, and runs in every save.** `on_change: [{when: [participant], set: {customer: participant.company, rank: participant.rank}}]` is XAF's `OnChanged`: whenever a `when` field differs from what is stored, the save sets the fields its rule names, and a rule's result sets off the next -- a participant sets the customer, the customer the fee, the fee the total. It runs whichever door the save comes through, REST, MCP and a mass update included; a rule never overwrites what the save already changed nor what an earlier rule worked from, so Discount and Total set each other without drifting. A line's rules run in its owner's save. The browser's and the terminal's forms ask `POST /_tide/on-change` as the person edits -- a choice at once, a typed value when they leave it -- and show what the rules set. `on_select` is gone: invoicing's product line fills its description and price with one change rule, now also over REST and MCP, where the two fields may be left out (`TIDE311`).

**A default may be worked out when the record is made.** `default: {expression: "now()"}`, `{expression: "add_days(today(), 7)"}` and `{expression: "$principal"}` start a new record at the moment, a week from today, and the person making it -- XAF's `AfterConstruction`. A default reads no field (`TIDE306`), `now()` may be read in a default only (`TIDE302`), and its type is the field's (`TIDE307`). The server works it out for the caller when the record is made: `POST /_tide/new-record` answers a new record's values, or a new line's when it names one of the record's own collections, leaving out what the caller may not read. The browser asks as a create form opens, as Save and New starts the next one, as a record is created from a picker and as a line is added; the remote terminal asks the same endpoint; the local terminal's service works it out in process. A line is asked for through its owner, whose create or update grant decides -- the terminal used to ask for the line entity's own create grant, which no other door asked for. **Breaking:** `default_factory: today` is retired -- write `default: {expression: "today()"}` (the AI-generation plan's `default_factory` is `default_expression`), and the manifest's form fields no longer carry `has_default` or `default_value`. Fixed on the way: a REST or MCP caller who left a defaulted field out of a new line, as the input said it could, had the save refuse the line as missing that field; the line now gets its default.

**A picker is narrowed by the record being edited.** A `lookup_filter` may read the record through `$this`: `customer == $this.customer` offers an invoice's address among its customer's, and on a line `any(links, course_type == $this.course.course_type)` offers a seat's hotel among those its course's type is linked to -- the course as it is being edited, before it is saved. `any(collection, condition)` folds one of the target's own collections, which is how a many-to-many through a link table reads. The browser's lookup dialog, the terminal's select and lookup dialog, the remote terminal and the REST client hand the values over beside the edge as `lookup_source.this`; the terminal asks its selects again when a value they read changes, keeping the current choice offerable. The save refuses a stored choice whose record changed under it -- `address no longer fits its lookup filter now that customer changed` -- and leaves alone one whose record did not change. The manifest's lookup contract lists the paths to hand over as `this`, and a collection whose lines read through their owner names it as `owner_field`; both are null where nothing reads the record, as `source` is null where no filter is declared.

**The terminal offers a sort only where the server answers it.** Its sort list offered every sortable column, so a reader without permission on a column -- or on a customer a calculated column walks to -- could pick a sort the server then refused. It now asks the service's two checks, the ones its totals already asked, as the browser's manifest does.

**A calculated field a query can compute is summarized, and a summary report sorts by it.** A field that already sorted and filtered -- one value from one row such as `quantity * unit_price` or `customer.full_name`, or a count of an associated collection the database answers -- may now carry a browse footer summary and be asked for in a query's `summaries`, over REST, MCP and in both renderers; the total is of the values a person reads, at the field's declared scale, over the whole filtered set. A summary report may sort by such a field, compare it in its criteria and group a listing by it. SQL takes every total over a derived table of the values, because SQL Server refuses to aggregate an expression holding a subquery. A summary is offered -- by the manifest and the terminal -- only to a reader who may read every entity the calculation walks into or counts, since one refused summary refuses the page it rides on; the remote terminal answers that from its session and so leaves out a total whose calculation walks into an entity not exposed over REST. What no query can compute is refused at compile time with the expression and the reason (`TIDE284`, `TIDE257`). Fixed on the way: a summary report whose criteria compared, or whose grouped listing grouped by, such a field compiled and then failed when run.

**A line's own field lock holds that field on that line.** A field of an owned row may declare `immutable_when` (`unit_price: immutable_when: "product.code == 'LIC'"`), and each stored line is judged on its own -- as stored, its owner as stored, the rows the lock walks to read as for any lock. The commit refuses a change to a locked field of that line; REST names each line's locked fields beside it as `_tide.locked_fields`; the browser's line editor and the terminal's close the field on that row while the others stay open. Before, the compiler accepted the declaration and nothing read it. A line not saved yet is not held to its fields' locks -- it has nothing stored to keep -- and the owner's lock on the collection still closes it to new lines. `presentation.line_locks` is the one answer every surface asks; `walks.state_walks` lays the rows a line's lock walks to, in-process and over the remote twin.

**A row policy reads a row of its own kind as stored, and the service's check agrees with the database.** A customer's policy following `referred_by.code` to another customer, or an invoice's policy looping back through its customer to an invoice, made the whole list fail with "related record failed its row-policy recheck": the database reads a row of the kind being judged as stored, while the service's check of each returned row held it to the policy again. That check now reads every walked row as the statement did -- as stored when its kind is already being judged, held to its own policies otherwise, and, when they refuse it, as a row with nothing in it rather than a refusal of the whole request. The in-memory store read a refused row as no reference at all, so `customer == null or ...` let through what SQL kept out; it now reads it as SQL's join does. `RelationshipLoadPlan.policy_stack` carries whose policies a read is already answering.

**The terminal judges a record by what its rules walk to, and by its calculated fields.** The terminal's list and a form's related lists paint rows, and a form decides which fields it offers to edit and whether an action is enabled, on its own side of the wire. Each now asks the records service for the record's state values -- the rows its rules walk to, read as the person signed in reads them -- so a rule walking `customer.code` no longer paints nothing, locks the field and hides the action on every record. Connected to a server, the remote twin reads the walked rows itself, one `in` query per hop for the page, and the server withholds what it withholds; an entity the person may not list is withheld whole. Fixed with it: the form judged its locks, appearance and actions over the session's stored values, which hold no virtual calculated field, so a lock reading one offered an edit the commit refused. `RecordsService.state_values`, `walked_values` and their remote twins are the one way to ask; the walk helpers live in `tide.walks`.

**What a reader is shown walks a reference too, as that reader reads.** The appearance REST sends on a record and on every row of a list or query page, a record's `writable_fields` and its actions' `visible`/`enabled`, and a record report's expressions now read the rows their conditions walk to -- read once for the page, laid as the reader reads them. Before, a rule walking `customer.code` painted nothing, locked the field and hid the action on every record, and a report expression walking it raised. A value withheld from the reader stays withheld at the end of a walk: the condition cannot be evaluated for them, so a lock holds, an action is not offered and an emphasis paints nothing -- including a `!=` that a withheld value would otherwise satisfy for every record -- and a report refuses (`403`), as it refuses a protected field item. The guard that refuses a withheld value to a condition (`GuardedConditionValues`) now reaches every row the record holds, and raises `WithheldValue`.

**A rule checked on a record in hand may walk a reference.** A validation, an `immutable_when`, an appearance rule, an action's `enabled_when` and a stored calculated field that walked a reference -- `customer.code != 'MORA'` on an invoice -- raised `cannot traverse int` on every save of every record of the entity, on both adapters; a lock or an action condition walking one locked every record or hid the action everywhere, and an appearance lock let the edit through. The commit now reads the rows a rule walks to, once for the save and held to their read criteria, and lays them on a copy of the values its rules read: the reference changed in the edit walks to the new row, a line's rule walks on past its invoice (`invoice.customer.code`), an invoice's rule walks through its lines (`sum(lines.product.unit_price)`), and a row the saver may not read reads as missing. A stored calculated field walking a reference stores what it read at the save, and the reference is saved as the identity it was. Fixed with it: the save checked each field's value -- required, ranges, choices -- over the values worked out for the rules rather than the values being saved.

**An appearance lock holds when its condition cannot be evaluated.** An `appearance:` rule with `enabled: false` whose `when` cannot be evaluated over a record -- a zero divisor, a value the reader may not see -- used to apply nothing, so the write it exists to refuse went through, at commit and in `writable_fields`. It now locks its fields (or the record), the way `immutable_when` does. An emphasis and `visible: false` still apply nothing when their condition fails.

**An owned row names the record it belongs to, and its rules read that record as it is being saved.** An invoice's lines are part of the invoice, and `line.invoice` now holds the invoice's identity wherever a line is read -- a service read, a page, an edit session, a commit's answer, REST and MCP -- on both adapters. Before, the SQL adapter dropped it while loading a record's lines, so it read `null` there, while the in-memory store kept whatever a line was seeded with and nothing for a line saved through the service; OpenAPI's line record declared it all along. So a line's calculated field `invoice.number` read blank on SQL, a row policy on lines walking `invoice.status` hid every line there, and a validation on a line reading `invoice.*` crashed in memory (`cannot traverse int`) and refused every save on SQL. While an invoice is being saved, a line's validations, the calculated fields they read and its stored calculated fields read the invoice **as it stands in the save**, unsaved changes included: the currency being saved, not the stored one, and an invoice not stored yet is there too. A read sees the invoice as stored. The invoice assigns the reference: a nested line in a request still has no `invoice`, a line in hand naming another invoice is saved under its own, and a commit no longer asks the database whether that invoice exists once per line. Also removed: the six `immutable_when: "invoice.status != 'draft'"` on `sales.InvoiceLine`'s fields, which nothing evaluated -- a posted invoice's lines are frozen by the lock its `post` transition derives on `lines`.

**A row policy may walk a reference on the in-memory store too.** A policy such as `customer.code != 'LOV'` on invoices raised `cannot traverse int` on the in-memory repository -- what `tide run` and `tide serve` use without `--database-env`, and most tests -- which followed only the walks of a declared filter; SQL always answered it. So did the read criteria of a row a walk, a count or an owned collection reaches, whenever those walked a reference or counted rows of their own. The service now tells a repository that holds plain rows which references each entity's criteria walk and which associated rows they count, and the in-memory store holds every row it reaches to its entity's criteria the way the SQL translator does -- including the guard that does not ask an entity's criteria again inside its own rule. Fixed with it, on both adapters: a reference display, and a calculated field walking to a row, checked that row's read policy again over its bare stored values, and raised when the policy walked a reference; both now check it as every other re-check does, with the walked rows in hand.

**A calculated field can count rows its record does not hold.** A virtual calculated field that folds its entity's own associated collection -- `count(invoices)`, `sum(invoices.total)`, `max(invoices.invoice_date)`, `any(invoices.is_draft)` on a customer -- is answered by the database, for a page in one statement (a correlated subquery per field, the same one a sort or filter by it compares), and the in-memory store answers it from its own rows the same way; no invoice row is read, held or returned. It sorts, filters and pages like any queryable field, and another calculated field reads it (`busy: invoice_count > 2`). It counts what its reader may read -- the counted entity's read policies and soft delete, the related list's rows -- and is protected to a reader who may not read invoices; the interim loads showed such a reader the full count. It is never capped: a thousand and one invoices count a thousand and one. **New refusal, `TIDE310`:** anything else that reads an associated collection, with the reason -- a fold mixed with the record's own fields, two lists deep, another record's list directly or through a calculated field read across a reference, text joined with `+`, or a collection without an `inverse`. `TIDE309` now tells a rule that counts its own record's list to declare such a field and read that. **The rules checked on a record see its calculated fields:** a validation, an `immutable_when`, an appearance rule at commit and an action's `enabled_when` read the record's virtual calculated fields as the model works them out, never masked for the reader; a record not yet saved counts an empty list. Fixed with it: a validation reading *any* virtual calculated field saw nothing and refused every save.

**A rule over associated rows is answered where the rows are.** A row policy, a `lookup_filter` or a named filter that counts an associated collection is answered by the repository in the statement that reads the row, and never re-evaluated over a record in hand. Where a check comes after the read -- the commit's policy check (update, or read for an action), the lookup recheck at commit, the REST record's `writable_fields` -- the repository is asked again, in one statement, about the row as stored now; a commit the policy refuses is refused before its values are checked. Nothing reads an associated collection's rows to answer a rule any more: the interim loads are gone. Counting rows of the rule's own entity (`count(customer.invoices)` in an invoice's filter) does not apply that entity's row policies again inside the count, on either adapter -- the SQL translator's guard against a policy recursing into itself, which the in-memory store now follows. Fixed on the way: a `lookup_filter` that counts was rechecked at commit over a row without the rows (a `TypeError` on SQL, a stale list in memory), and so was an invoice row policy counting its customer's invoices on SQL; SQL `get_many` ignored the counted entity's read criteria, so a reference display behind a counting policy counted soft-deleted and hidden rows; the REST advisory re-evaluated update policies over the projected record and named fields the commit would refuse; the reference application's demo seed still wrote `invoices: []` into customers.

**Wire break: an associated collection is no longer part of its record.** A collection without `cascade` -- `crm.Customer.invoices` in the reference application -- is now *absent* from the record on every surface: a `RecordsService` read, page, edit or action session, duplicate draft and commit answer; REST records and lists; the OpenAPI read component; MCP records; the API client and the remote twin. Absent, not an empty list: an empty list would claim the customer has no invoices. A client that read `customer.invoices` reads `sales.Invoice` through the related edge below instead; an MCP agent finds the way in the entity schema, where the collection carries `related_by: customer` -- search `sales.Invoice` by `customer` -- and an owned collection carries none. A **record report** whose detail band is an associated collection lists it through that same edge, as the reader, up to 500 rows, and refuses beyond that rather than leave rows out. Owned collections (`sales.Invoice.lines`) are unchanged. What stops with it: a customer page read every invoice of every listed customer and each invoice's lines -- it now issues no invoice statement at all -- and a customer update wrote all of the customer's invoices back through the customer. A declared rule that counts an associated collection -- a row policy, a named filter, a `lookup_filter`, a virtual calculated field -- is answered by the database where the rows are (above). The in-memory repository now finds those rows the way SQL does, by the reference that points back, instead of a copy kept inside the parent. Associated collections are no longer audited as a field of their parent: their rows are audited as records of their own entity. A rule path two levels down (`invoices.lines` from a customer) now loads the second level for the rows loaded only for it; it used to rely on those rows being visible anyway.

**The related edge: one owner's associated rows, read as a page of their own.** A query and a distinct-values ask may carry `related: {entity, field, identity}` -- "the rows `entity.field` holds for record `identity`" -- and the server narrows the queried entity by the collection's own inverse (`POST /api/v1/invoices/_query` with `{"related": {"entity": "crm.Customer", "field": "invoices", "identity": 2}}` is customer 2's invoices). It is the edge alone, like `lookup_source` and `named_filter`: no condition or expression rides with it, and anything else in it is `422`. Asking for one owner's rows is reading that owner, so the owner is read first as the caller and refuses as its own read does -- `403` without the owner's read grant, without the collection field's read, or when a row policy hides the owner; `404` when there is no such owner -- and then the queried entity's own `list` grant and row policies apply as to any query. Everything a query does comes with it: sort, column filters, summaries, distinct values and cursors, and a cursor is pinned to its owner -- one issued for one customer's invoices fits no other customer's, nor the unnarrowed list. An owned collection is refused (`400`): its rows are part of the record. The API client and the remote twin send it, and omit the key when a query names no edge, so such a query is byte-identical to what it always sent. The web's related list and the terminal's, below, are what ask for it.

**A form section over an associated collection is a related list.** `crm.Customer.edit` now shows the customer's invoices: `- collection: invoices` with `view: sales.Invoice.browse`. Such a section names a **browse view of the collection's target** and declares **no actions** -- its rows are not part of the record, and an invoice is edited as an invoice. The compiler refuses an inline editor there, a browse of some other entity, no view at all (which would otherwise drop the section without a word) and an action bar, all as `TIDE244`; a section over an owned collection still names an `inline_edit` view. The manifest describes the section as `source: "related"`, with the target's `query_path` and `resource_path` and the browse's columns this principal may read, less the inverse that names the record the list is shown inside; it is left out where the collection field is withheld or the target may not be listed, which is where the related edge would refuse. Both renderers show it, below. **`tide db inspect --runnable` proposes related sections**: every foreign key is turned around into an associated collection whose section shows the child's own browse, with no inline editor and no actions, and nothing is declined any more -- a table pointing at itself, a cycle and a chain of any length are proposed like any other key, because a related list is read through its own query and never loaded with the record. (They were declined while collections were loaded with every row.) `synthesize_collections` returns the collections alone, and `MAX_COLLECTION_CHAIN` is gone. Studio's Layout dialog offers an inline editor only for an owned collection, and no action bar on a related section. It **adds a related list** for an unused associated collection: the offer is marked `related` and names the target's browse views, and the section written is `{collection, view}` with no action bar -- the shape the compiler requires. `StudioViewAvailableCollection.inline_views` is now `views`, beside `related`, and `add_view_collection` takes `view`.

**The web shows a related list.** An open customer's tab panel now carries an **Invoices** tab: the invoice list's own grid, asking `/invoices/_query` with the related edge, sorting and paging on the server, with a funnel on each filterable column whose values are drawn through the same edge -- so they are this customer's values, not every invoice's. The manifest section gains what a list needs to be asked, all from the browse it names: `sortable_fields`, `filterable_fields` and `page_size`, each only on a related section (the contract refuses them on an owned one). The rows are never part of the customer's draft or its save. A row opens as an invoice by the modality rule -- in a new tab while the customer is being edited, so the draft cannot be lost, with the list asking again when the person returns; in place while it is only being read, and **Close** walks back. A create form shows no related list: there is no owner yet. The list keeps its own column layout, apart from the invoice browse. `TideApi.distinct` takes the edge; `TideApi.query` takes anything with a `query_path`.

**The terminal shows a related list.** An open customer's record screen lists its invoices under an **Invoices** title: the invoice browse's columns this principal may read, less the customer, read through `sales.Invoice`'s own query with the related edge a page at a time -- the browse's `page_size` -- and asking for the next page when the cursor reaches the last loaded row, with a line beneath saying how much has arrived (`3 records loaded  ·  All available records loaded`, or `No Invoices`). Locally and against a remote server it is the same edge: the remote twin sends one `/invoices/_query` carrying `related`. A row is drawn the way the browse draws it, by the same function: a file as its name, a reference as the name the page already carries, and the row's appearance on every cell (a cancelled invoice is muted). The rows are never part of the session -- the screen does not load, draft or save them. The list is offered exactly where the web's is: not on a create screen, which has no owner yet, and not where the collection field is withheld or the target may not be listed. In the terminal the list is read-only in v1: no sort, column filter or opening a row from it -- the invoice is opened from its own browse.

A rule checked on a record **may not read an associated collection** (`TIDE309`): a validation, an appearance rule, an action's `enabled_when` or `visible_when`, an `immutable_when`, a stored calculated field (worked out on the record a commit holds), or a report item that reads a collection without `cascade` -- `count(customer.invoices)` on an invoice, say. Those rows are a list of another entity, and with the on-demand collections design they stop being part of the record at all, so such a rule would see none, always. It is refused at compile time instead (the design's D3), before the rows leave. A named filter, a row policy, a `lookup_filter` and a virtual calculated field may still read one. No rule in either reference application did.

The SQL repository **loads a page's collections a level at a time**, not a row at a time. It used to ask for each listed row's collections separately, and recursively: a 25-row page of invoices read its lines in 25 statements, and a page of customers read every customer's invoices and then every invoice's lines the same way. It now issues one statement per collection per nesting level, for up to 500 parents at once (`inverse IN (...)`). The 1,000-item cap stays per parent and still refuses rather than truncates. It is applied inside the statement (`row_number() over (partition by` the parent), so a parent with twelve thousand rows costs the cap plus one before it is refused, not all of them. Rows of a collection without `order_by` now come back in primary-key order, where before they came in whatever order the database chose. Nothing else a reader sees changes: the same collections, rows and criteria. This is the first half of the on-demand collections design (`docs/superpowers/specs/2026-12-05-on-demand-collections-design.md`). Lists still load every collection a principal may read.

The reference invoice has **a calculated column to try**: `due_date`, `add_days(invoice_date, 30)`, stored nowhere. Its list shows it between the invoice date and the customer, and sorts and ranges by it as it does by a stored date; its form pairs it with the invoice date as a value. The form's header is now authored as pairs -- number and status, the two dates, customer and currency -- so the two-column header reads the same compact or not.

An expression's values are spelled **`null`, `true` and `false` only**. The compiler also accepted Python's `None`, `True` and `False` -- a second spelling of each that nothing documented -- and now refuses them with `TIDE301`, saying what to write.

An **entity's `filters:` are offered by every browse view of it**, ahead of the view's own -- XAF's `[ListViewFilter]` on a class, declared once instead of once per list. The key was accepted and type-checked and read by nothing, as was `filters:` on a form, lookup or inline-edit view. A browse view now starts from its entity's filters, so the manifest, the named-filter query edge, saved views, the export, the terminal and the SQL readiness check all see them with no change of their own, and an entity's filter is held to the same `TIDE296` rule as a view's. Refused: `filters` on a view that is not a browse, or on an entity no browse view lists (`TIDE258`), and a browse filter reusing a name its entity declares (`TIDE259`) -- one name is one filter, because a saved view points at it by name. The reference invoice now declares `drafts` and `high_value` on the entity and keeps `attention` on its browse; what the list offers, and in what order, is unchanged.

An expression now reads **a missing value the way SQL does**, in Python too. A comparison with a missing value is *unknown* -- not false, and not an error -- `not` keeps it unknown, `and`/`or` are decided by a part that decides them, arithmetic with one is missing, and `iif` takes its `otherwise`; `== null` and `!= null` (or a `$` parameter bound to nothing) still ask whether it is missing. Wherever a condition decides something, unknown is not true. The SQL a query is translated to always worked this way, and the Python evaluator -- which re-checks a row policy before a write, validates a commit, decides locks and action states and works out calculated values -- did not: `amount >= 1000` over no amount was an error, which failed the whole list when a row policy said it, and `status != 'void'` was *true* for a row with no status, so the in-memory repository listed rows SQL left out and a policy re-check could pass a row the query would not have returned. The two now give one answer row for row, on both adapters. **Behaviour changes on a missing value:** a row policy, lookup filter or named filter written `x != v` leaves the row out (write `x == null or x != v` to keep it); a validation assertion is not met where it used to pass (`x != v`) or fail the request (`x > v`); a validation `when` over it does not apply; `immutable_when` does not lock where an evaluation error used to; an action whose `enabled_when` reads it shows disabled instead of hidden; and `iif(amount >= 1000, 'large', 'small')` is `small` on the record, as it already was in a sort or filter -- the gap the calculated-field section documented is closed. Text joined to a missing value with `+` is missing rather than the word `None`. A withheld value or a zero divisor is still an evaluation failure, and still hides an action and locks a field.

A record can now name **a file another store keeps**. `type: file` meant a document TIDE stores itself, which needs a column and a table and so was refused in a legacy database (`TIDE290`) -- the applications that most often arrive with documents could declare none. A file field with `remote: {key, size, filename}` is the other shape: `key` names the stored text fields that hold the object's key (joined in order; a row with any part empty has no file), `size` and `filename` optionally name where the row keeps what a person is shown, and `filename` may be a calculated field. The field has no column, is read-only, and is allowed in a legacy database and beside kept documents in a managed one. Every surface sees what it sees for a kept document -- the same four-part description, the same `…/{id}/_files/{field}` download -- so reading the file is reading the record, and a principal who may not read a key field may not read the file. The bytes come from an HTTP store named by `TIDE_REMOTE_FILES_URL` (a template with `{key}` and optionally `{filename}`, both percent-encoded whole, the key never in the host) and an optional `TIDE_REMOTE_FILES_HEADER`; environment only. An unconfigured server still serves records and answers `503 remote_files_not_configured` to a download; a store that will not answer is `502 remote_file_unavailable`, and neither repeats the address. **Nothing uploads through a remote file field yet**, so `max_size`, `accept`, `required`, `column` and `immutable_when` are refused on one (`TIDE299`); `TIDE298` refuses a `key`, `size` or `filename` that cannot hold what it is asked for. The described file's `size` may now be `null` on the wire (a row that recorded none), which the Web control shows as no size rather than `null B`. Fixed on the way: **the API client refused any record that held a file** -- `tide run` against a server could not open a record with a document on it; a described file now decodes to its key, as the service gives it.

A **calculated field can now be sorted and filtered by**, not only read. A virtual computed field used to be a value that appeared once a record was in hand, and every query refused it unless its expression was nothing but a path through references. The rule is now about what the expression is: **one value from one row** -- the row's own stored fields, a walk through references, arithmetic, comparisons, the scalar functions, and other such fields, including another entity's reached through a reference (`customer.full_name`). Such a field sorts, filters, pages and enumerates in both adapters and on every surface, a view's named filter may read it (`TIDE296` now refuses only a field a query cannot compute, and says to write its expression in the filter), and SQL translates it in place. **A decimal answers at the scale it declares**, rounded half away from zero in the database and on the record alike, so the number a person reads is the number a filter compares; a page boundary is the database's own answer for the sort expression, so paging never rests on two calculations agreeing in the last digit. A field built from a walk also *reads* now: `concat(code, ' / ', customer.last_name)` used to show blank, because nothing loaded the customer -- only a bare path was followed. The rows a page's calculated fields walk to are loaded once per page. Asking is still reading: a field that reaches a row or a field the principal may not read is protected on the record, refused as a filter or sort, and absent from the manifest's sortable and filterable lists. What stays a value only: an expression that reads a collection, text joined with `+` (use `concat`), and the several-argument `min`/`max`; a calculated field is still not summarized, and reports still sort by stored fields. **New refusal, `TIDE297`:** a row policy or a `lookup_filter` may not read a virtual computed field -- both are checked again on the stored row, where nothing is calculated, so such a rule could never have worked; it used to fail at SQL readiness or silently hide rows. SQL readiness now translates every calculated field. Fixed on the way: paging a sort over a yes/no field raised on the second page (a bare `True` is a constant SQLAlchemy only tests for equality).

A view's **named filter is now an expression**, applied where the rows are read. `filters: {name: {label, criteria}}` always validated `criteria` as a full boolean expression, but the runtime turned it into a list of `field op literal` conditions and silently dropped any filter that was anything else -- an `or`, a function, a path through a reference, a count over a collection. Now the records service adds the declared expression to the query beside the caller's conditions and the row policies, so a page, its cursor, the footer summaries, a column funnel's values and an export all answer for the same filtered set. **A filter travels by name**: a query carries `named_filter: {view, name}` (an export, the name alone) and the server reads the expression from its own model, the same bargain a lookup filter's edge makes. No request has a place for an expression. **Wire change:** the presentation manifest lists a filter as `{name, label}` -- `conditions` is gone -- so a client and server must be of the same version. **Asking is reading:** a filter whose expression reads a field or crosses into an entity the principal may not read is left out of the manifest, and a query naming it anyway is `403`; a name that is no declared filter of a browse over the queried entity is `400`. `TIDE296` refuses a filter over a virtual computed field at compile time (saying to write the path, when the field is only a path), and the SQL readiness check now translates every view's filters so an expression SQL cannot carry stops the server starting. The in-memory repository learned to follow a reference inside a declared criterion, which it could not do before (`customer.name` raised); that also repairs a lookup filter that walks a reference. The Web grid, its funnels, the export and a Home tile send the name; the terminal sends it too and offers every declared filter; MCP's `search` takes conditions and abstains. The invoicing application gains **Needs attention** (`status == 'draft' or total >= 2000`).

`tide db inspect` takes **`--preset xpo`** for a database a DevExpress XAF/XPO application owns. The framework's own tables -- the type registry, model differences, security (the users table holds password hashes), audit trail, report and dashboard layouts, KPI, workflow and state machine -- are left out by default and marked so in `--list`, separately from tables the person deselected; naming one with `--table` brings it back with its references intact. `OptimisticLockField` and a foreign key into `XPObjectType` are not mapped, and are reported once per kind instead of once per table. Without a preset nothing is left out by name. Independently of any preset, a column whose name is expression syntax (`From`, `Class`, `In`) is now proposed as `from_`, `class_`, `in_`: before, the field compiled and could never be named in a rule, a filter or a calculated value. Checked against the real Training Planner database, read-only: 34 framework tables left out, 61 entities proposed, the lock counter left unmapped on 42 tables, and the proposal passes `validate_schema()`.

Expressions gained ten **scalar functions**: `iif(condition, then, otherwise)`, `concat(...)`, `pad_left(value, width, fill)`, `is_empty(value)`, `year`/`month`/`day`, `add_days(date, days)`, `to_date(value)` and `start_of_week(date)`. Until now the language had arithmetic, comparisons and six functions, and no conditional at all -- so a display name built from two columns, a `2026-03` period column or a rule about "this week" could not be written. Each function has one meaning in three places: the compiler types every call and refuses one it cannot answer (`TIDE306`: a decimal joined as text, a computed pad width, calendar arithmetic on a datetime), the Python evaluator answers for a record in hand (`iif` computes only the branch it returns), and the SQL translator emits the same answer for SQLite and SQL Server, so a row policy or lookup filter using them runs in the database. A missing value answers nothing, except that `concat` reads it as empty text and `is_empty` says yes. Weeks start on Monday regardless of the SQL Server session's `DATEFIRST`. `docs/EXPRESSIONS-AND-VALIDATION.md` carries the table and the XAF-criteria equivalents. Deliberately out: `now()` and any datetime arithmetic, formatting decimals or dates as text, and functions in a view's named filters (those are still direct comparisons).

A scalar field may declare `values:`, captioning the codes it stores. A legacy integer column usually carries an enumeration whose member names live in the application that wrote the rows, not in the database; this says what they are without changing what is stored. The column stays an integer in SQL, in filters and over REST, and the map decides two things: a reader sees the caption on every surface, and a writer may only choose a declared code -- refused in `RecordsService`, so it holds for the terminal, the browser, REST and MCP alike. An uncaptioned code is shown as itself rather than blanked, because a legacy column holds values nobody wrote down. The terminal and the browser both offer a dropdown of the captions without the field becoming a `choice`, and `tide db inspect --runnable` names each table's plain integer columns in a comment, since reflection cannot read an enumeration.

A virtual computed field whose expression is nothing but a reference path -- `course.course_type.name` -- now **reads, sorts, filters, pages and enumerates**. Before, such a field compiled, appeared as a column and showed blank on every record, because nothing loaded the rows the path points through, and it was refused by every query like any other virtual field. The compiler marks the shape; a page resolves each path with one batched read per hop; both adapters answer filters, sorts, keyset boundaries and distinct lists on it (SQL as a correlated subquery, grouped through a derived table for SQL Server); and the rows it passes through keep their say -- a target a read policy refuses or a deleted marker hides reads as empty in the value and in the query alike. Only a principal who may read the whole path may ask about it: anyone else reads the value as protected, is refused the filter or sort, and is not offered either by the presentation manifest. Any other virtual expression still stays out of queries, and a path field cannot be summarized.

Two field types carry clock values: **`time`**, a wall-clock time of day, and **`duration`**, a length of time. They travel as `"09:00:00"` and ISO 8601 `"PT1H30M"`, are shown and typed as `09:00` and `1:30` in both renderers (seconds only when they are not zero), sort, take range filters, and are converted by one codec (`tide.temporal`, with its browser half) that every layer shares. A managed database stores a `time` as `TIME` and a `duration` as a float of seconds; a `time` held in a legacy numeric column of seconds since midnight -- how DevExpress XPO stores a `TimeSpan` -- declares `stored_as: seconds` (`TIDE295` on any other type), and `validate_schema()` accepts the owning application's float column under either type. `tide db inspect` now proposes a native `TIME` column as `time`; a float of seconds cannot be told from a number and is changed by hand. There is deliberately no `float` type.

An entity may declare `soft_delete: {field: ...}`, naming the column that marks a row deleted instead of removing it -- DevExpress XPO's `GCRecord`, which holds a random integer on every row the owning application deleted. The compiler derives a row policy from the declaration, so every existing reader excludes deleted rows with no call-site changes: browses, lookups, collections, aggregates, summaries, exports, reports, REST and MCP. A deleted record asked for by identity answers *not found* rather than *forbidden*; a reference to one still names it, because history must say what it pointed at; the commit refuses a reference newly changed to point at one and never re-checks a stored one; uniqueness ignores deleted rows, and the unique index a managed database gets for such an entity covers live rows only. Delete writes the marker -- a random positive integer for an integer marker, `true` for a boolean -- and moves the concurrency token, with the declared `on_delete` contract still governing live referencers. `tide db inspect` recognises `GCRecord` and proposes the declaration, so an XPO schema is adopted with deleted rows already excluded. `TIDE294`. There is no restore, purge or "show deleted" view, and `datetime` markers wait for aware-datetime normalization.

A reference field may declare `lookup_filter:`, one boolean expression over the target entity naming which rows are eligible to be chosen -- "only active products on new invoice lines". Every picker narrows by it (the terminal's select and lookup editors, the browser's lookup dialog, remote mode -- each names the reference edge on its query and the server resolves the rule from its own model), and the commit refuses a newly chosen row the criterion excludes, whichever surface chose it. A stored reference that arrives unchanged is never re-checked, so history referencing since-retired rows stays editable; the criterion gates the choosing moment, not the past. The terminal's select editor also keeps the stored row offerable when it is not among the options, which closes the recorded screen crash for stored keys outside the 500-row window.

Here, "compiler" means a **metadata compiler**, not native executable or Python
bytecode compilation. It turns an application's YAML into a validated,
resolved, immutable `ApplicationModel`; production still runs the ordinary
Python TIDE runtime and application handlers.

The compiler currently provides a strict versioned source schema, duplicate-key
detection, source-located diagnostics, project path confinement, cross-file
relationship and view resolution, safe expression validation, computed-cycle
detection, JSON Schema export, and immutable normalized model output.

An action may declare a `transition` over a `choice` field. The compiler
derives the action's state guard and, where a transition sets `locks_record`,
the `immutable_when` of every ordinarily writable field; it checks stamp
targets rather than writing them, and refuses a declared state no transition
reaches. That last check found one: `sales.Invoice` declared `cancelled` with
no action producing it, while the demo data seeded a record already in it, so
the reference application gained the `void` action that makes the state
reachable -- `void` and not `cancel`, because the form action bar owns that
name and an entity may no longer take it (`TIDE276`). The generated Contacts application emits the block from its plan
instead of a hand-written guard string.

An action may declare `parameters:` — the typed input it needs at the moment
of execution, in the same scalar declaration reports use. One block lands on
all four surfaces: the REST invoke body is the parameters object itself, the
generated MCP tool grows a typed `parameters` argument (required in the tool
schema when any declared parameter is), and the Web and terminal renderers
open a dialog for an action with a required parameter while an optional-only
action stays one click. The `ActionService` owns the payload for every door —
string forms accepted, defaults filled, refusals gathered under
`action_parameter`, an undeclared action holding to the empty payload the
transports used to enforce one by one — and coercion runs before the
idempotency fingerprint, so two spellings of one request replay as one
request. Invoicing demonstrates both dialog rules: `void` requires a `reason`
recorded to the new `cancelled_reason` field, and `post` declares an optional
`occurred_at`, the seam the fake-data seeder always used to backdate posts
through the real pipeline, now a declared door for any caller holding the
permission. The `TIDE292` identifier gate covers report parameter names too:
a dashed name used to compile cleanly and crash `tide serve` at MCP startup,
since every declared name becomes a field on the generated tool arguments.

A column's filter popover speaks **operator modes by field type**: dates a
From/To pair, numbers Min/Max, text a Values-or-Contains toggle, and the
enumerable kinds keep their distinct-value checklist — one active mode per
column, an emptied popover releasing it. The query wire changes not at
all: the operators (`gte`, `lte`, `icontains`) were always in the
contract, and the funnel stops being the only caller that never emits
them. Saved views store the new kinds as `conditions` beside their
membership map, so a range relights its bounds on restore and a Home tile
counts the same window the browse shows. `datetime` columns deliberately
keep the checklist until aware-range semantics are settled.

A declared rule's severity now means something: **`warning` gates the
commit until acknowledged, `info` never gates**. Errors refuse as they
always did; a warning-only refusal lists its rule ids and the caller
resubmits naming the ids it accepts — the repeatable
`acknowledge_warnings` query parameter on the create, update and action
routes, the same-named argument on the MCP mutation tools. The commit
proceeds only if every warning raised is listed, so a warning appearing
between the two requests still gates, and acknowledgement is per request,
never stored. Info issues, plus the warnings that were accepted, ride the
success as `_tide.notices`. The browser renders the question as an amber
**Save anyway** panel rather than a red failure, the terminal as a
confirmation dialog, and an agent on MCP must name what it accepts — the
reason the gate is deliberately stricter than the XAF ancestor, whose
warnings never block: a warning attached to a success is a warning no
client is obliged to render. The severity had been schema-legal since the
initial commit and documented with an example, while the service
evaluated warnings and silently kept only the errors. Invoicing ships the
first rule: an unusually large line quantity warns at the invoice save,
and one acknowledgement covers every line it fired on.

A selection can be **mass-updated**: one change applied to N chosen rows
by the service that owns single-record updates, under the existing
`update` permission — no new YAML, no new permission dimension. Every
per-record rule meets each row exactly as a hand-made edit would (row and
field policies, `immutable_when`, validation, the warning acknowledgement
gate, optimistic versions, per-row audit events), each row is its own
commit, and the answer is a per-row outcome report rather than one error:
eighteen updated, two refused, each refusal carrying the single-record
code and issues. `POST {resource}/_mass-update` joins the set-shaped
doors wherever update is exposed — typed by the same generated update
input the PATCH door validates with, each target spelling its version the
way `If-Match` does — and the manifest names the door, the version field
and the bound only where this server generates it and the principal may
update, so one absence covers the old server and the read-only principal
alike. The browser selects rows in a checkbox gutter and asks through one
dialog with an amber Apply-anyway for warning-only refusals; the terminal
marks rows with Space and walks the same acknowledgement through its
standing warnings screen. References and files stay out of both dialogs
deliberately — a mass-assigned reference would skip the `on_select`
assignments a hand pick applies, and a staged file claims exactly once —
while the service door accepts what the update contract accepts. MCP
abstains: an agent already holds the single update tool and the report is
for a person reviewing a set.

The web lands on **Home**: a personal dashboard assembled from what the
principal keeps rather than declared in YAML. Saved views are tiles wearing
their live numbers — the browse's declared summaries, guaranteed a count,
asked of the ordinary query door under the saved components — and open
their browse with the whole state relit; the navigation becomes workspace
tiles; the summary reports become shortcuts into the existing preview. One
new REST door serves it: `GET /_tide/saved-views`, the principal's whole
catalogue with view names attached. Home keeps the clean URL as the
default landing, and an unknown view in a shared link now falls back to it
rather than to the first navigation item.

A record can be **duplicated** into a new unsaved draft of what a person
could have typed on the original: writable scalars, chosen references, and
owned collection rows minus their identities and computed values — never
identity, workflow state, stamps, file bytes, or anything field security
protects. The rule lives once in `RecordsService.duplicate_draft`; REST
serves it as `GET {resource}/{id}/duplicate-draft` wherever get and create
are both exposed, the terminal browse gains a Duplicate button beside Edit,
and the browser record's footer reopens the form in create mode seeded with
the draft, defaults intact for anything it does not carry. The draft goes
through the ordinary create, so the new record allocates its own number,
starts in the default state, and recomputes its own totals. MCP abstains.

The headless runtime adds secured record/query/action services, a repository
protocol with in-memory and synchronous SQLAlchemy Core implementations,
`RecordSession`, computed master-detail values, field protection, validation,
action-owned state, idempotency, and optimistic concurrency. Managed SQLite
schema creation and legacy no-DDL mappings are executable. SQL predicate,
reference-path, and single-collection aggregate row policies are pushed into
root queries. SQL Server schema/query compilation and an opt-in live integration
suite establish it as the first multi-user target. Secured keyset pagination
uses opaque, principal-bound continuation cursors with matching behavior in the
in-memory and SQLAlchemy adapters. Action idempotency plus action/CRUD audit
state now share storage-neutral contracts with in-memory and explicitly managed
SQLAlchemy implementations; protected change values are redacted and
interrupted reservations fail closed instead of executing a handler twice.
Opt-in REST deletion now crosses the same service boundary, with
explicit permission/exposure, row-policy and version enforcement, stable
reference conflicts, and transactional relationship behavior in memory,
managed SQL, and legacy no-DDL SQL.

Repository transaction scopes now keep SQL ownership in the current execution
context rather than one mutable thread identifier, so concurrent requests
cannot overwrite each other's bypass protection. The yielded repository still
joins nested work and the original repository is still refused inside its own
scope.

Milestones 0 and 1 are substantially implemented, and the secured application
core milestone is complete. The v0.1 compiler, resolved-view provenance, typed
expressions, headless services, in-memory and SQLite repositories, tests, and
executable invoicing workflow are implemented. Direct, reference-path, and
single-collection aggregate SQL policy translation and secured keyset
pagination are executable. Collection hydration now applies source-field,
target-entity, and target-row authorization through bounded relationship load
plans. Durable action reservations plus channel-aware action and CRUD audit
rows are implemented for memory and SQLAlchemy stores. SQL Server dialect
compilation is covered, with live certification available through an opt-in
integration suite.

Shared SQLAlchemy cursor storage preserves exact typed continuation state across
runtime restarts and processes while storing only hashes of bearer tokens. An
adapter-independent, read-only OpenAPI 3.1 preview now generates typed
Pydantic record/page schemas and explicitly exposed list/get contracts.

An entity may declare `appearance:` rules -- what a record means on sight,
before anyone opens it. A rule is a boolean `when` over the entity's own
fields, an `emphasis` from a closed set (`info`, `success`, `warning`,
`danger`, `muted`), and optionally the `fields` it speaks for; naming none
speaks for the record. Rules are ordered and the first match owns a target, so
precedence is read off the page instead of assigned as a number. The compiler
checks the condition is a question rather than a value, that named fields
exist, and that no two rules share a name (`TIDE280`). Evaluation is
server-side, per record, beside the workflow locks and action guards, and the
verdict travels as `_tide.appearance` on record responses **and on query
pages** -- a rule that only shows its colour once the record is open is not a
warning. Nothing matched means nothing is sent, so an application with no
rules pays nothing.

A rule may also carry `enabled: false` or `visible: false`. `enabled: false`
locks what it speaks for -- a field, or every ordinarily writable field when
it names none -- and is enforced where `immutable_when` is enforced, so the
service refuses the write and REST and MCP honour it rather than the browser
alone; the locked fields simply leave `writable_fields`, so there is no second
list on the wire saying what the first already says. `visible: false` hides a
field from a screen and is presentation only: the value is still in the record
the API returns, and a principal who must not read it is stopped by a field
permission. It requires `fields:`, since hiding a record is narrowing which
records appear, which named filters and row policies already do and which
paging and counts account for (`TIDE282`). Both are subtractive -- a rule may
not grant either (`TIDE281`) -- because granting would have to overrule the
workflow lock or the permission that withheld the thing. The evaluator moved
to its own module (`tide/appearance.py`) so the service can enforce a lock
without importing the presentation layer, which reaches the data layer, which
reaches back into the service.

The invoicing demo seeds a ninth invoice: a draft with no lines, which totals
zero and therefore cannot be posted. It exists because `nothing_to_post`
declares that state interesting and nothing in the seed matched it -- a rule
the demo never fires is a rule nobody meets, and the checked-in screenshots
now show both of the application's rules rather than one. The seeded numbers
reach `INV-2026-0009`, so a fresh run allocates `INV-2026-0010` first.

That number used to read `INV-2026-000010`: `allocate_invoice_number`
rendered six digits while the seeded history wrote four, so every invoice
created in the demo looked unlike every invoice already in it. The 2026-08-04
decision log had noticed and filed it as luck rather than intent ("seeded
values are four digits and generated ones six"), and it stayed invisible only
because the two never appeared side by side. The ninth invoice put them there.
The generator now renders the width the application's own history uses.

A browse view may declare how the browser offers editing: `settings:
{edit: inline}` puts the selected row's writable scalar columns into
editors in place, while the default `form` keeps today's record screen.
The setting rides the ordinary browse-settings layers -- application
defaults, presets, an entity's presentation block, the view itself -- and
the closed set is validated at every declaration site (`TIDE285`),
because a typo that silently fell back to form editing would be a switch
nobody knows is off. The terminal deliberately ignores it and keeps its
form. The manifest carries the resolved mode to remote renderers.

The filter contract gained membership and enumeration. `in` takes a
non-empty list of typed values and keeps rows whose column equals any of
them -- with a null element meaning blanks count as chosen, because SQL's
IN alone never matches NULL and both repositories must agree on what the
blank checkbox means. `POST .../_distinct` answers one column's distinct
values under the caller's conditions: bounded at 200 with a truncated
flag, ordered ascending with a null last, row policies applied, and a
reference column named through the same batched display machinery grids
use. Conditions still only AND together; `in` is the one disjunction,
scoped to one column's values.

Permissions beginning `tide.` are reserved for capabilities the framework
itself answers for. An application declares one in `permissions:` and grants
it through a role exactly like its own -- so the single role expansion still
decides everything and administration is not a second authority -- but it may
not invent one, because a permission nothing checks reads as a granted
capability while granting nothing (`TIDE286`). There is one today,
`tide.users.administer`, and the reference application declares a role that
grants it and nothing else: administering who may sign in is not a reason to
be able to sell anything.

A query may now ask for aggregates beside its page. `QuerySpec` carries
`(field, function)` requests from a closed set -- `sum`, `count`, `avg`,
`min`, `max` -- and the page answers each over the **whole filtered set**:
the same filters, search and row policies as the records, and none of the
sort, limit or cursor, so the value is true however far anyone has paged.
Both repositories answer identically because the primitives are the four
aggregates every database computes the same way, and `avg` never reaches
one: it is the service dividing sum by count exactly and rounding half-even
to the field's declared scale. The semantics are SQL's -- aggregates answer
for values, so a count is of non-null values, a null joins no sum, and an
empty set answers null for everything but `count`'s zero. A summary over a
field the caller cannot read is refused the way reading it would be. On the
wire the request is a `summaries` list on the `_query` body, the answer a
`summaries` list on the page envelope, and the MCP `search` tool speaks the
same shape -- so an agent can ask what the draft invoices come to without
paging through them. A browse view declares what its footer wants with
`summaries:`, one function per shown column, checked by the compiler against
the column list and each field's type (`TIDE283`, `TIDE284`); the
presentation manifest carries the declaration filtered the way columns are,
so a principal who cannot read a column is never handed a request the server
would refuse. The invoicing browse declares a count of numbers and a sum of
totals, which is also where the demo's footer comes from.
Regenerating the terminal screenshots also found two stale selectors in
`tools/capture_screenshots.py`, left behind when collections gained per-name
widget ids; the tool runs outside CI, so nothing had said so.

**A record keeps its documents in fields.** `type: file` joins the closed
field types: the field holds an attachment's key, the bytes live outside
every database on a filesystem the deployment names, and the metadata --
filename, type, size, digest, who uploaded it and when -- is a framework
table in the application's own database. So the schema says what each
document *is*: a purchase carrying a `quotation`, a `supplier_invoice` and a
`warranty` is three declared fields with their own labels, layout, field
security and audit, rather than three anonymous rows in a bucket beside the
record. Where documents are genuinely unbounded, that is a collection of
file-bearing child rows, composed from the same primitive rather than built
as a second system.

An author states a bound (`max_size`, required) inside the bound the
framework states (100mb), and may narrow what a picker offers (`accept`).
Everything that decides about a *value* is refused, because the field does
not hold one -- comparing, defaulting, masking or computing a random key
would be a declaration that compiles and does nothing (`TIDE287`-`TIDE291`).
A file field is not something a query may ask about either: one gate refuses
it for sorting, filtering and summarizing together, so no surface has to
remember the rule. Legacy databases are refused at compile time, where no
column could be created anyway.

Uploads are staged and claimed at commit, because a create has no record yet
and a form somebody may still cancel is no place to write business data. The
claim asks four things -- does the key name an upload, is it still unclaimed,
was it staged for this entity and field, and was it staged by the identity
now committing -- since a staged key is a bearer token until it is claimed,
and an identity that has merely seen one must not be able to attach somebody
else's document to its own record. Refusals are validation issues on the
field: from where the person stands, a key that will not claim is something
wrong with the file they picked, not a locked door.

**A workflow lock freezes a file field only once it holds a file.** The
countersigned copy arrives *after* the invoice is posted, which is the real
order of events, so a locked record still accepts a document it does not have
and refuses to exchange or remove the one it has. It is derived rather than
enforced twice -- the field compiles to `(<lock>) and <field> != null` -- so
the one `immutable_when` machinery every renderer, REST and MCP already asks
decides it. The reference invoice declares `signed_document` and demonstrates
exactly that: on a posted invoice every other field has collapsed to
read-only text while this one still offers a picker.

Downloading is scoped to the record, so the ordinary record read applies the
entity permission, the row policies and the field's own read security before
a byte moves, and missing, forbidden and unauthenticated answer as they do on
the record route. Nothing deletes bytes inline: releasing a file starts a
grace clock, because a download may still be streaming and a crash must leave
a sweep something to reason about. `tide attachments check` reconciles the
two stores in three directions -- rows without files, files without rows, and
digests that moved, the last never swept because those bytes are the only
copy of whatever they have become.

The browser gets the control: a picker when empty, and one line when filled
-- the filename is the door, the way a reference value is itself the link to
the record it names, with the size beside it and replace and delete as the
same trailing icons the reference well carries. Replace but not delete on a
field the model requires, since a mandatory document can be exchanged and
never removed. The terminal reads documents and does not move them, showing the
filename and never the key. MCP carries the projection and no content tool,
because handing file bytes to an agent is its own decision.


### Terminal client

The record form **no longer offers an editor for a calculated field**, and **shows a virtual one's value**. It kept its own copy of "may this field be set?" -- readonly, and `write:` -- and the copy forgot `computed`, which every other door reads through `field_is_writable`: a calculated field declared without `readonly:` got an input, a posted invoice kept **Save** enabled over it, and the stale-edit review listed it as a field to choose between. The form now asks the one rule. And a session opened in-process holds the stored row, where a virtual calculated field has no column, so the form showed it blank -- while the same form over REST, whose session comes from a projected GET, showed it. The form now reads the projected record once when the session lacks a value it shows; the session itself stays the stored row, because it is what a commit writes and what the audit compares against. Found by giving the reference invoice its first such field.

**Line editors follow the same rule, and the line grid shows calculated values.** The editors under a collection's grid had a third copy of the rule, which knew `computed` and `readonly` and nothing else. So a field policy that withholds a line field from a principal (`write: sales.invoice.audit` on the price, say) still gave that principal an editor; a line's own key, or its reference back to the owning record, listed in the inline view, became editors too. The web left out all three. Both surfaces now read one predicate, `line_field_is_editable` (beside `field_is_writable`, which it builds on), and the terminal checks the field policies the way its record form does. The web's own copy of the list went with it, unchanged in effect. (`write: action_only` and `write: system` were never a gap: the compiler requires them to be `readonly`.) A virtual calculated line field was a blank column in-process, for the same reason the record's were. It now comes from the one projected read, by line key, and stays out of the lines Save sends. A line changed in the form shows the server's answer for it until Save, as the record's calculated fields do.

Every terminal screen composes `TideHeader` rather than Textual's `Header`.
The one it replaces registers four title watchers when it mounts, and their
callback queries the `HeaderTitle` its own `compose` has not mounted yet,
catching only `NoScreen`. In that window -- one message cycle, and wider on a
loaded machine -- `NoMatches` leaves the callback, leaves the message pump,
and ends the application. It cost one CI run on the Windows job. `TideHeader`
puts the title into the widget as it is composed, so there is no moment when
the answer is unknown, and tolerates the absence rather than dying of it.

The initial Textual adapter now interprets resolved browse and
form metadata for secured create/edit, inline InvoiceLine editing, validation,
cancel/save, optimistic-concurrency feedback, and audited invoice posting. It
can now select an explicitly configured SQLAlchemy deployment repository;
managed deployments use durable cursor, idempotency, action-audit, and
record-audit stores.

Stale TUI edits open a three-way Original/Current/Your draft review. Users
may reload, continue inspecting their draft, or explicitly choose Current/Mine
for every overlapping field before rebasing. Non-conflicting draft fields are
retained automatically, while newly immutable workflow fields are never carried
forward.

The invoicing TUI also provides Invoice, Customer, and Product workspaces,
nested create-and-select lookups, and confirmed, permission-driven Customer and
Product deletion with readable reference-conflict feedback in local or remote
mode. An explicit deterministic Faker seeder supports empty managed development
databases. The selected Invoice can now be rendered
through a secured report service into a Textual preview, controlled CSV,
standalone HTML, or an A4 PDF with shared field formats. A second bounded
posted-sales report groups authorized invoices by Customer/Currency and
calculates invoice count and Decimal sales totals.

That summary is now a **grouped, parameterized listing**. Naming `columns:` on
a summary report makes the matching records themselves the detail rows: each
`group_by` run heads its own contiguous slice and closes with the aggregates
as a subtotal, and the same aggregates -- folded through one accumulator, so a
group total and the grand total cannot disagree -- close the report at the
foot. The group fields are prepended to the declared sort, which keeps every
group one run and leaves the declared sort ordering the rows inside it.
Without `columns:` a summary keeps its one-row-per-group shape, and both
shapes gained the grand-total footer they previously lacked. Report
parameters are typed and validated in the report service alone -- every
surface sends strings -- and a criteria clause comparing against a declared
optional parameter that was not supplied is **dropped**, so the posted-sales
summary answers "everything", "since a date" or "a period" from one
declaration. The terminal asks for parameter values before building, with
blank meaning omitted; the browser asks with a form built from the
presentation manifest, which now carries each summary parameter's name,
label, type and required flag -- required meaning "the caller must supply
this", since a declared default satisfies the service on its own. An
all-optional summary builds in the browser immediately and the form narrows
it; one with a required parameter waits for the form instead of rendering
the service's refusal; dates get native pickers, and exports send the values
the visible preview was built with, so a download cannot disagree with the
screen. Record reports carry no parameters over the manifest, because their
identity is bound from the URL. HTML, PDF, the
Textual preview and the Web preview render groups as bands inside the one
detail table; CSV re-flattens them into leading columns repeated per row,
because a spreadsheet has no headings to put them in and a row that does not
say whose it is cannot be pivoted. The grouped document crosses REST intact:
the wire model carries the group slices and the typed client refuses one
that names rows outside the table.

### Qt client (retired 2026-08-10)

This renderer was removed. It is recorded here because it existed for most of
the project's life and shaped several contracts that remain; see the decision
log for why it went and what was kept. Everything below is past tense.

The optional PySide6 client reached full parity on the reference application
over the typed FastAPI client, with no local database dependency: cursor-backed
browse, search and sort; per-principal column layouts; a shared-YAML grouped
sidebar with retained per-view workspace state; metadata-driven Customer,
Product and Invoice forms; debounced multi-column lookups with authorized
nested **Save & Select**; transactional InvoiceLine drafts; three-way
Original/Current/Draft conflict review; the capability-gated Post action with
save-before-action ETag chaining and idempotency; and record plus summary
report preview with controlled CSV, HTML and PDF export.

It was removed on 2026-08-10, in one commit of roughly 10,000 lines. The
contracts it forced into existence stayed: the versioned presentation manifest,
renderer-neutral form-layout resolution, the shared field-state and three-way
conflict contracts, and batched reference displays on `QueryPage`.

### Carrying records off

A browse view can now be taken away as a file. `POST {resource}/_export/{csv|xlsx}`
carries the view name plus the same filters and sort the grid sent; the cursor
and the page size are the server's, because how far an export walks is a bound
it owns rather than one the caller names. The service pages the same secured
query the grid ran, so row policies, field reads and the row-policy recheck
all hold without being restated, and the columns are the view's declared ones
in declared order -- so the file is reproducible from the query alone, and two
readers exporting the same query get the same bytes rather than each other's
column arrangement.

Gated by `tide.records.export`, the second capability in the reserved `tide.`
namespace, additional to `list` rather than a replacement for it. It is
deliberately **not** a confidentiality boundary and the documentation says so:
a caller holding `list` can already page every row an export would carry. What
it separates is reading a grid from carrying it off, which is a distinction
deployments make -- and what makes that real rather than decorative is the
log, which now writes a `records.export` event naming the principal, the view,
the format, and how many rows of how many left. The log allowlist gained
`rows` and `total`: two integers rather than a truncation flag, because they
say more and the allowlist drops booleans by construction.

Bounded at 10,000 rows, which is not about secrecy either -- it is what stops
one request becoming an unbounded scan on a shared server. The file still
arrives and says it is partial, the way `_distinct` returns 200 values and
reports that it truncated. Where the format has room the file says it in
words: the workbook's second sheet, `Export details`, carries the conditions,
the sort and the count. A CSV says it in its filename, which gains a
`-partial` qualifier, because `render_csv` writes the table and nothing else
on purpose -- a CSV export exists to be sorted, filtered and pivoted, and a
preamble row breaks exactly that. Both responses carry `X-Tide-Export-Rows`
beside `X-Tide-Export-Total`, so a client knows before it opens the file.

XLSX holds numbers as numbers, which is the only reason to prefer it, so the
export renders its table twice: once as text for anything that reads text,
once as typed values beside it. Which cells are typed is decided by the
*column* rather than by the value -- a reference stores an integer identity
whose text is a customer's name, and typing by value would have put `1` in the
cell where the grid showed `ACME - ACME Ltd`. The workbook also turned out
*not* to be inherently safer than CSV about formulas, which is what this
started out assuming: openpyxl infers a cell's type from what it is handed and
infers `formula` for anything beginning `=`, so a stored `=SUM(A1:A9)` was
being written as something Excel evaluates. The guess is overruled per cell
now, which is better than CSV's apostrophe rather than merely equal to it --
the value survives intact instead of carrying an escape into whatever reads it
back.

Optional, like PDF. XLSX sits behind a `spreadsheet` extra, and the
presentation manifest's `export_formats` is filtered twice: by whether the
principal holds the capability and by whether the server has a writer for the
format, so a renderer can never present a download that would come back a 503.

Formats are narrower than a report's on purpose. A 10,000-row PDF is not a
document anybody wanted and HTML of a grid is a worse CSV, so neither is
offered. The terminal and MCP deliberately abstain: the export service is
surface-neutral, so the terminal costs a screen rather than a contract when it
wants one, and an MCP client can already page the query and format it however
it likes. Honouring the reader's on-screen column order stays out too -- the
grid saves only order and widths and cannot hide a column, so the set is the
same either way and only the order would differ, which is not worth making
presentation state into a wire concept.

One extraction came with it. `_format_field` and `_format_scalar` were private
to `ReportService` and a browse export needs exactly the same answers, so they
moved to a shared `FieldFormatter` that the report service now delegates to.
A protected value answers as blank there rather than falling through to
`str(value)`: reports never met the sentinel because they format declared
report columns, and a browse view can name a field a field policy protects.

A report exports as a workbook too, beside CSV, HTML and PDF, and needs no
extra capability -- a report is already gated by its own permission and export
comes with it. One writer serves both kinds now: `render_xlsx` took a browse
export and only ever wanted two things out of it, so it takes those instead,
and `ReportDocument` already carried everything the second sheet needs.

Sheet one is the flat table and nothing else. A grouped listing flattens the
way its CSV flattens, with the group values repeated as leading columns,
because a spreadsheet pivots for itself and a banded sheet is not a table.
Sheet two is where the rest goes: the header text, a record report's own
fields, each group's values and subtotal, and the grand total. That last one
needed a heading, `Report total` -- a subtotal and a grand total are the same
labels over different scopes, and the sheet was printing the same block twice
explaining neither, worst exactly when a single group makes them identical.

Typed values reach the workbook without touching the report contract.
`ReportCell` carries text and only text, deliberately: it is mirrored to the
wire by `TideReportDocument`, which forbids extras, so it cannot grow a field
without breaking every report at once. The values travel beside the document
as `TypedReport` instead, server-side and positional over the detail rows.
`build` and `build_for_record` keep the shape every caller has; `build_export`
and `build_export_for_record` are the same work returning the pair. Record
columns decide by the *column*, so a reference and a choice stay untyped and
their text reaches the cell; aggregates decide by the value, which is safe
precisely there because `_initial_aggregates` seeds every one as `0` or
`Decimal(0)`.

And a defect went with it. `TidePresentationReport.export_formats` defaulted
to every format unconditionally and was never set, so a server without
`reportlab` offered a PDF download that answered 503 -- the same rule browse
export had just been written to follow, broken for reports. Report formats are
now derived from what the process can actually write, PDF included.

### Web renderer

The browse toolbar carries an **Export** control where the principal holds the
capability -- a button for one format, a menu for more. It sends the conditions
on screen rather than the rows the browser is holding, because the grid is
virtualised and what is loaded is a page rather than the table, and it warns
before handing over a capped file, naming both numbers.


The shell now carries TIDE's own identity instead of a template's. The primary
hue moved from framework-default blue to a sea-teal, the sidebar ink took the
same cast, and headings, the wordmark and report titles render in a bundled
Bricolage Grotesque while data stays in the named system stack -- tables are
the instrument, headings are the voice. A three-crest tide-line marks the
connect headline, the sidebar wordmark and the workspace title, and nothing
else. Choice values wear a soft identity tint chosen by their own text -- six
buckets carrying no success green and no danger red, because the framework
cannot know whether an application's `posted` is good news -- so the same
value wears the same tint on every screen of every application and a status
column reads at a glance. A resolving reference shows an ellipsis instead of
flashing its raw key. On a phone, the browse toolbar became one wrapping row
instead of six stacked full-width controls, so the records start a screen
earlier; the grid's meta strip stopped wrapping mid-word; the record action
bar's clusters each keep to their own aligned row; the report paper gives up
its desktop minimum height and side padding at phone widths, so a
three-column summary fits 375px without cutting a column; and a one-row lines
table stopped reserving a hundred pixels of emptiness that pushed its own
editors below the fold.

The record screen now ranks its parts. Group names are eyebrow headings under
the one display-face title; text controls are filled wells while buttons keep
the raised card background, so "type here" and "click here" stop wearing the
same coat; the label column narrowed from 10rem to 8rem, which is the
difference between `MORA - Mora ...` and the customer's actual name; and
read-only values share their label's baseline. Collections left the record
card entirely: with no YAML-declared tabs, every collection renders in one
tabbed panel below the record -- one tab per collection, the first open, the
strip visible even for one -- so the record's fields keep the full card width
and a second collection is a visible tab rather than more page. A YAML tab
layout keeps its declared shape. The line editor is an inner card wearing the
selection's primary as a left accent, the same edge the selected table row
carries, and its heading says which row it is editing ("Line details · row 2
of 3"). An empty editable collection invites the first row in the manifest's
own words; a domain action steps back to an outline while the draft is dirty,
because the natural next step is Save and two filled buttons shout over each
other.

The reference well carries two more of the reference application's
affordances. An open-record door deep-links the referenced record's own
screen in a new tab, so an open draft can never be lost to a side trip; it is
offered only when the capability-filtered manifest carries a browse view with
a detail form for the target entity, which means a person without access to
Customers simply gets no door. A clear control empties a reference through
the same draft path as selection, and only where the model says empty is a
legal value -- emptying a required reference could only manufacture the
service's refusal, so the control does not offer to.

Where a reference is read rather than edited -- a locked field on a posted
record, a collection row, a browse grid cell -- the resolved name itself is
now the door. Following it navigates in place with one marked history entry,
and the opened record's Close walks back to exactly where the person was;
modified clicks still open a tab, because these are real anchors. The
editable well's door keeps its new tab deliberately, since a side trip from
an open draft must not be able to lose it, and grid links stay out of the
tab order so the grid's roving tab stop keeps owning the keyboard.

Three more of the reference application's habits followed. Entry arrives in
runs -- a stack of paper forms, one after the other -- so the create screen
gained **Save and New**: the record is written, the form comes back empty with
the model's defaults in place and the cursor in the first field, and the grid
behind it refreshes for whenever the run ends. Plain Save still closes to the
grid, and a record that already exists is offered neither, because it is one
record. A collection's row controls moved above the rows they act on; below
the table they sat under an editor card whose height changes with every row
selected, so the control being reached for was somewhere new each time. And
the sidebar names the application version the manifest already carried, so a
support conversation can start with which build is on the screen, and grows a
filter box once the navigation passes ten entries -- a group whose every entry
the filter removed leaves with them, since a heading over nothing is a promise
the list is not keeping.

Both renderers now draw an application's conditional appearance rules. The
browser gives a marked row a left edge and a wash, carries the same edge onto
the card of the record it opens, and marks a named field's value in the grid
and its label on the record; the terminal, which has no wash to give a row,
colours the row's cells. Neither ever sees a rule -- the server sends a
verdict -- and an emphasis a renderer does not know is left undrawn rather
than drawn wrong, since a server may be one version ahead of the bundle.

Column reordering now starts only at the grip dots. The header cell used
to be draggable as a whole, so grabbing the resize border started a
native drag instead: the column appeared to shift, and because the drag
swallowed the mouseup, the resize tracker kept resizing after the button
was up. The grip is revealed by opacity rather than display, because a
drag source that goes display:none between mousedown and the drag
threshold makes Chromium abort the drag before it starts.

Identity administration reaches the browser. A principal holding
`tide.users.administer` gets an **Identities** entry below the application's
navigation -- and in the workspace select a phone uses -- listing the accounts
with their roles and sign-in state beside the compiled roles and what each
grants. Accounts are created, regraded, disabled and given new passwords
there; roles are reported and never offered for editing, because a role is
authored in YAML. A refusal comes back in the server's own words, including
the one that will not let the last enabled administrator take its own way
back in. The screen is framework chrome rather than an application view: it
travels in the same `?view=` parameter under a name no compiled view can
hold, and it loads as its own chunk when it is opened. The reference
application grants `administrator` nothing else, so the shell now answers a
principal with no browse views at all by opening on Identities instead of
"No available workspaces".

Every stored column in the browser's grid now carries a funnel, the way
the reference application's grids do. It opens the column's distinct
values as a checkbox list -- served and bounded by the server, captioned
codes as their captions, references by name, a `(Blank)` entry for empty
cells, a search that narrows the list in place, and Apply/Cancel staging.
The list arrives fully checked when the column is unconstrained and
exactly as applied when it is, and it reflects every other active
condition but never the column's own, so an applied filter can be widened
from its own popup. Checked values become an `in` condition beside the
named filter and the search; the funnel stays lit while its column
constrains the view, and checking everything releases it, because a
filter that admits every value is not a filter. The summary footer
answers for the same filtered set, so the count follows the checkboxes
with no extra wiring.

The browser edits rows in place where a view asks for it. Double-click or
Enter starts the edit by reading the record fresh -- what is writable, what
an appearance rule locked and which version the row is are the server's
current word, not the page's memory -- and the columns that may change
become compact editors: text and masked numbers, dates, a tick box, the
captioned dropdown. Enter saves, Escape cancels, and leaving a dirty row
saves it the way the reference application does. The save is the form's own
diff through the same version-checked PATCH: nothing is sent that did not
change, a refused save keeps the row editing with the offending cell marked
and the field's words on the feedback line, and a stale row stops editing
and says the record moved. References and collections stay the form's
business, as does creating, which needs fields a grid does not show. The
demo's Products browse works this way; invoices keep the form, where their
lines live.

Both also answer a browse view's `summaries:` declaration. The browser draws
a footer band under the grid, each answer beneath the column it describes in
that column's own format and alignment, scrolled with the columns and living
outside the grid's keyboard pattern; the terminal draws a one-line bar under
the table. The author picks the function and each renderer owns its words --
`Sum`, `Count` -- and a count is printed as a number of values, never in the
column's money dress. The values follow every search and named filter and
answer for the whole filtered set, so three loaded rows under a bar that says
nine is the feature working, not a mismatch. An aggregate over nothing is a
dash, and a view that declares nothing pays nothing.

A study of the reference EMS application then tightened the dress. Group
captions are bands with their own background, spanning their panel edge to
edge -- the floating eyebrow that preceded them read as one more field label.
Tabs are underlines on a hairline rail rather than filled pills. Record
navigation is a pair of chevrons and the reference picker is an ellipsis
button riding inside its own well, combobox-fashion; their names live on as
accessible labels, and the words they no longer print were width. The native
date input's calendar indicator sits at the trailing edge where every other
control puts one, a label sits 8px from its control while field columns sit
24px apart -- proximity now says what belongs to what -- and field rows and
panel padding tightened a step throughout. With the record itself as the
scope, a lone record report is simply **Preview**, and the invoicing
application's own action labels dropped the object they repeated: **Post**
and **Void**, changed in the YAML where a label belongs, so every surface
follows.

A reference picker showed the literal word `uniqueid` where the record's display value belonged. `display: uniqueid` compiles to a template with no placeholder, meaning the name of the field to show, and the two web formatters resolving the same declaration disagreed about that: one substituted `{braces}` only and returned everything else verbatim. Both now read one rule. Field labels are 14px and wrap instead of 12px and truncating, which was sized for a label stacked above its control; the colour was already 5.6:1 on the light card and 6.4:1 on the dark one.

The closed-set field editor is a code-owned `Select` rather than a native one, so its popup is styled like the rest of the application. The general scalar editor now uses the vendored `Input`, whose styling it had been carrying a drifted second copy of. A boolean is still a native tick box and the phone navigation is still a native select, both for stated reasons.

Form fields put the label beside the control from 768px up, and stack it above below that. A label above doubles the vertical space a record needs -- the same budget the field cards used to waste -- and a form is read down its value column, which is how the terminal renderer already draws one. A Playwright journey measures it at 1440px and at 375px, because jsdom computes no layout.

The Web renderer uses TIDE-owned username/password sign-in by default, backed
by a separate local identity file rather than application or legacy-database
tables. The first `start.bat web` or `web-demo` run prompts for the local
`admin` password. Optional provider-neutral OIDC remains isolated for future
deployments, but no third-party login is required. See
[Web authentication](docs/WEB-AUTHENTICATION.md).

Password work-factor upgrades now compare-and-swap the hash they verified, so
an administrator's concurrent reset always wins. Concurrent requests crossing
a session's revalidation boundary reuse the first refreshed result rather than
turning the second request into a false expiry. Windows identity-file ACLs are
granted to the process token's SID rather than the mutable `USERNAME`
environment value, and access is checked after hardening.

Form fields are no longer cards. Each one used to be a bordered, padded box
around its control — 84px of row to show a 36px input — so a thirteen-field
invoice was taller than a 1440×900 screen and its lines collection sat
permanently below the fold. A field now spends 24px on its label and gap and
nothing on packaging: the same invoice went from about 640px of rows to 424px,
and the collection plus the line editor beneath it are visible without
scrolling. A writable field is an input and a locked one is text, which is a
plainer read-only signal than a filled box and costs no height. The rule was
written twice, in the editable and read-only renderers; it is now one module
both import.

A Designer save no longer leaves the file carrying the timestamp of the file
it replaced. Permissions still carry over; `shutil.copystat` was copying mtime
with them, and git compares size and mtime before content — so a save that did
not change a file's length was invisible to `git status`, to `git diff`, and
even to `git add`. Found by reordering a row through Studio and finding a
clean tree afterwards. Receipts a save writes beside a checked-in application
are now ignored as `**/.tide/designer/`.

The browse grid is one tab stop instead of one per row. Every rendered row
carried `tabIndex={0}` and no key moved between them, so a keyboard user paid a
tab stop per visible row and — because the list is virtualized — could not
reach a row outside the rendered window at all. It now follows the ARIA grid
pattern: the selected row owns the tab stop, Up/Down move it, Home and End
reach the ends of what is loaded, and moving it selects, so `Open` and the
record pane follow the caret the way they already follow a click. The tab stop
is derived from the selection rather than stored beside it, so the two cannot
disagree. Found by driving the built renderer from the keyboard; every unit
test and journey passed with it broken.

The record action bar survives a phone. Its two groups shared one unbreakable
line, so at 375px the actions were laid out from 249px to 416px and clipped
rather than scrolled: `Cancel`, `Save`, `Preview` and the domain actions could
not be reached by any means, while the document reported no horizontal
overflow at all -- which is why nothing that asks the page how wide it is had
ever noticed. The footer now wraps. Letting the groups shrink instead was the
first attempt and is recorded because it is the instructive one: every button
came back inside the viewport and `Preview Invoice` printed across `Next`.
`mobile.spec.ts` therefore asserts both properties at 375x812 -- nothing off
the screen, and no two controls on top of each other. 375px is the supported
floor, because the Web UI is the only surface a phone can run.

The browser tab now says which screen it is showing. It read `TIDE Framework`
on the sign-in form, on a browse and on an open record alike, so two tabs of
one application were indistinguishable and the history was a column of
identical entries. It is now `<screen> · <application>`, most specific first
because a tab truncates from the right, and the record's half is the same
string its heading renders rather than a second derivation of it. The browse
yields while a record is open, so there is one writer and no restore-on-unmount
to get the ordering wrong. The shell name lives in `index.html` and in
`SHELL_TITLE`, which is a duplicate that cannot be removed -- the document
needs a title before any script runs -- so a test asserts the two agree.

There is also a favicon, an SVG carrying the mark the sidebar already wears.
The journey asserts the served content type, because the SPA catch-all answers
an unknown path with `index.html` and would have made a missing icon look
present.

Asking whether a browser already has a session is no longer answered as a
failure. `GET /_tide/browser-auth/session` returned 401 when no cookie was
presented at all, which is what every cold load of the Web UI does, so the
first thing anyone opening the console found was a red line on a page where
nothing had gone wrong and nobody had tried anything -- and the server log
carried the same. It now answers 204, and keeps 401 for a cookie that was
presented and rejected, which is a real failure and worth seeing. The two were
indistinguishable before, to the console and to the client alike.

The bundle is split. Everything shipped in one 563 kB chunk, so reading the
sign-in form meant downloading the data grid, the form editor, the editable
collection, the conflict review and the report preview first. The entry is now
331 kB: the shell is a 179 kB chunk, the record screen 49 kB, the report
preview 7 kB. The shell is fetched while the sign-in form is on screen rather
than when it is submitted, so the split buys a smaller first paint without
paying for it with a blank frame. A journey holds the entry under a stated
ceiling, because a single static import would quietly undo all of it.

`/docs` renders under TIDE's own security headers, because TIDE now serves
Swagger UI rather than pointing at a CDN. FastAPI's page is a CDN script tag, a
CDN stylesheet, a CDN favicon and an inline initialiser, and `script-src 'self'`
— sent on every response whenever TIDE owns identities — refused all four, so
the page answered 200 and drew nothing under exactly the configuration
`docs/WEB-UI.md` describes. The exposure tests asserted the status code and
were green throughout.

swagger-ui-dist 5.32.13 is vendored at `src/tide/api/swagger_ui/`, Apache-2.0,
with `PROVENANCE.md` recording the version, sizes and checksums; the assets are
served from the application under `/_tide/docs-assets/`, registered only when
the description is, so they are withheld with the document they draw. The
initialiser is a generated same-origin file rather than an inline block, which
is what lets `'self'` cover it without a hash or `unsafe-inline`. **No security
header changed**, and a Playwright journey now loads the page under the real
headers and fails on any CSP refusal — which is the layer the status-code tests
could not reach. The page also needs no network: the CDN was taking 14.6s where
this was found, and answers not at all on an isolated machine.

`/redoc` is still FastAPI's, still CDN-hosted, and therefore still blank under
those headers. A second vendored megabyte for a second view of the same
document did not look worth it; the decision log says so rather than leaving
the asymmetry to be discovered.

`docs/WEB-UI.md` carries the current feature list.

Seven Playwright journeys run against a real `tide serve` hosting the built
bundle at its own origin: password sign-in, browsing, a record's nested lines,
create/edit/reload, drafting an Invoice through both lookups and posting it,
report preview and export, and a two-tab stale-edit conflict. They replaced a
single smoke test against a static copy of `dist/`. An eighth check measures
form density in a browser, through both a draft and a posted invoice so that
each renderer is covered.

A ninth drives the browse from the keyboard alone -- tab in, arrow down, Enter
-- and asserts that one more Tab leaves the rows, which is the claim jsdom
cannot make and the one the roving tab stop exists for.

**One box over everything**: the header gained a search that asks the new
`POST /_tide/search`, where the server sweeps every REST-listed entity whose
application-declared searchable fields this identity may read -- through the
same secured lookup the reference pickers use, so the entity permission, row
policies and field security decide what a search can see, and sweeping an
unreadable field is refused before it can become a probe. Hits come back
bounded and grouped in model order, each naming itself through the entity's
own display template; the panel renders each hit as a door with the standing
reference-link behaviour, withholds a group whose entity has no view in the
manifest, and a truncated group says "first matches only". A journey against
the real stack searches "consulting", meets a product and a customer in the
same panel, and opens one.

What is searchable is one declared list: the entity's `search_fields:`, the
same list its lookups already search. The reference application's invoices
joined it by `number`, so a clerk finds an invoice from the one box, and the
identity that may read invoices alone finds exactly those; the per-field
`searchable:` flags that two reference fields carried were read by nothing on
any surface, and the reference model no longer shows them.

The schema then stopped admitting that spelling at all: `searchable:` on a
field is refused by the loader and the exported editor schema alike, because
a directive the loader swallows without effect teaches whoever reads the file
something false. This is not counted as the kind of breaking authoring change
that demands a new `schema_version`: no document that meant anything changes
meaning, since the key never did anything -- an author who wrote it was
already not getting what they asked for, and is now told so at the source
line instead.

The record's audit trail reached this surface as a **History** tab on the
panel below the open record, after its collections -- present exactly where
the entity declares audit and the session's capabilities grant viewing it,
absent rather than empty anywhere else. It renders the wire's bounded
newest-first trail and its redaction vocabulary without re-judging either:
redacted changes stay `[redacted]`, field-only changes are a name alone, and
changed fields speak the form's declared labels. Saving or running an action
marks the open panel's history stale so it asks again, and a journey against
the real stack now creates a customer, renames it, and reads both writes back
from the trail.

A browse grid can be arranged by the person reading it. The toolbar's
column chooser opens the manifest's offer -- `available_columns`, every
readable non-collection field of the entity -- and an arrangement chooses
which the grid shows, in what order, under what names; a rename shortens
a label that reads long in a header. The arrangement is stored on the
server per principal and view, a sixth framework store reached through
`/_tide/view-state/{view}`, and validated once in a service every
transport shares: a real browse view, real readable fields, no
collections, no repeats, bounded labels. The YAML `columns:` stay the
only declaration -- the arrangement is an overlay in the XAF
user-differences sense, and Reset to default returns to the declaration.
Adding a column never refetches records, because a list row already
carries every readable field; funnels and sorting follow the shown
columns, because the manifest's capability lists widened to the whole
offer; exports keep the view's declared columns, because the export is
the view rather than one person's arrangement of it. While an
arrangement is active it is the order authority and the drag-remembered
client order stands aside -- without that rule a chooser reorder was
silently beaten by any column ever dragged. Parent-type property paths
(`customer.city` as a column) stay out deliberately as their own
contract decision; the terminal and MCP abstain, the same split as
search and export.

A grid state can be named and kept. "Save current view" beside the
named-filter dropdown stores the screen's components -- the declared
filter, the funnel checks, the sort, and a snapshot of the columns as
arranged -- as one of up to twenty saved views per browse, per person,
in a seventh framework store reached through `/_tide/saved-views/`.
Selecting one restores the components wholesale, so the controls
relight exactly as saved rather than the rows merely matching; the
snapshot outlives a reset of the standing arrangement, which is what
makes it a state worth naming. Validation happens once in a service
every transport shares, with the funnel and sort fields judged by the
same field-type rules the manifest's capability lists are built from;
what a stored value matches is deliberately not re-validated, because
a replayed condition goes through the query service like any other.
Search text is not part of a saved view, edits after selection are
just edits, and the terminal and MCP abstain.

### Machine interfaces and AI-assisted generation

`tide serve` requires a 32-character-or-longer development bearer token in
`TIDE_API_TOKEN` and binds to loopback. Under `--auth development` the Web
renderer now opens with no credential at all -- the connect screen offers
**Open without signing in** instead of a token box -- so checking a screen no
longer means moving a 32-character secret into a browser by hand. The session
carries the `--principal` and `--role` the server was started with, which is
also how to see an application as one role meets it. The REST API is unchanged
and still wants its bearer token. Three fences hold the mode to one machine and
none of them is a document: the bind must be loopback (refused at startup),
`build_fastapi_app` refuses to attach it to a production identity adapter, and
any request whose `Host` header names something other than this machine is
answered `403 non_loopback_host` -- which is what closes DNS rebinding, since
an attacker domain resolving to 127.0.0.1 is same-origin to the browser and
neither the bind address nor the absent CORS headers can see it. See
[Open any application while developing](docs/WEB-UI.md#open-any-application-while-developing). The Windows `start.bat api-demo`
shortcut generates one for local testing and prints the `/docs` address.
The separate `start.bat api-check` command securely prompts for that printed
token and verifies authentication plus application/wire compatibility through
the reusable remote client. `start.bat remote` then runs the same Textual
workflow through that API without giving the TUI a database connection string.
`start.bat mcp-demo` mounts authenticated schema/record/audit resources,
structured search and explicitly exposed CRUD tools, plus the Invoice Post
domain action at `/mcp`. They reuse the same service authorization, generated
inputs, protected values, exact types, concurrency, idempotency, correlation,
audit history, and principal-bound cursors as REST.
Use `start.bat mcp` for the equivalent persistent local SQL Server host.

Where the server owns the identities -- `--auth local`, and only there -- it
now registers an identity administration surface behind
`tide.users.administer`: the compiled roles and what each grants, the accounts
with their roles and sign-in state, creating one, replacing its roles,
enabling or disabling it, and replacing its password. Roles themselves are
compiled and stay that way; what is administered is *assignment*. Until now
that lived only in `tide auth`, which means a console on the server, so
withdrawing a role from somebody who left required SSH.

Two invariants hold wherever the request comes from: an account may not be
left with no roles, and the store may not be left with no *enabled* account
that can administer it -- a disabled administrator does not count, because the
guard is about who can still sign in. Deleting an account is deliberately not
offered, since disabling is reversible and is what the console offers.
Refusals are told apart -- 403 for the permission, 404 for an account that is
not there, 409 where the store's state refuses, 400 for a request that was
wrong -- and none of them repeats a value it refused, because one of them is a
password. An account on the wire carries when its password last changed and
nothing else about it; the store's listing never loads a hash at all, so there
is no projection to remember. The bootstrap stays on the console, because a
running server cannot be the only way into an application whose accounts are
all locked out. Administration is not exposed over MCP: an agent that can
grant itself a role is an agent with every role.

The separate `tide mcp dev` stdio server exposes compiled project resources and
can turn an AI-authored sequence of logical TIDE operations into a deterministic
approval-required application proposal. It can also render that proposal into
a deleted temporary tree, run the normal compiler plus bounded static contract
checks, generate default views, and exercise fixed transition/sequence
templates through isolated in-memory CRUD, authorization, action, report, HTML
and optional PDF checks. It returns exact artifacts, hashes and a diff, but has
no MCP-side apply/workspace-write or arbitrary code/path tool. An explicit
local `tide app apply` command can bind those values to an absent destination,
require the exact interactive approval challenge, and atomically publish a new
application with an audit receipt; it never edits an existing application. Try
the complete local client workflow in the
[AI-assisted generation tutorial](docs/AI-GENERATION-TUTORIAL.md), and see
[AI-assisted application generation](docs/AI-APPLICATION-GENERATION.md) for the
architecture and security contract.

The repository now includes `applications/contacts`, a compact second
application backed by a checked-in structured generation plan. Its 12 generated
artifacts are compared byte-for-byte with a fresh no-write candidate, while the
real approval/apply boundary is exercised only in a temporary workspace.
Application-owned deterministic demo and Faker providers support Companies,
Contacts, references, editor/viewer roles, and an idempotent Archive action.
The same browse/form contract is resolved through shared, Textual, and Web
entry points, and the service workflow is certified against both in-memory and
managed SQLAlchemy storage. Windows shortcuts expose its TUI, Studio, Web,
REST, and runtime-MCP surfaces.
The generic seed command now requires an explicit application `--role`; the
remaining Invoicing-specific `sales_clerk` default was removed, and the Windows
Invoicing shortcut now uses the generic repeatable `--count NAME=NUMBER` form.
Every application's local identity store is now ignored by pattern rather than
by name, so a new demo shortcut cannot leave a password hash in reach of
`git add`. The superseded `docs/examples/first-application` copy was removed;
[Build your first TIDE application](docs/FIRST-APPLICATION.md) now follows the
maintained `applications/contacts` sources directly.
The developer shortcuts take the application as an argument instead of existing
once per application: `start.bat demo contacts`, `start.bat web-demo contacts`,
and a single `npm run dev:app -- --app <name>`. The documented `contacts-*`
names still work, and a third application needs one settings block in
`start.bat` and no `package.json` entry at all.

Reports reach MCP, closing the one surface that still did arithmetic by hand.
`ReportExposureSource` had carried `mcp: false` since the exposure contract
was written, compiled into every model and read by nothing; it now serves
each opted-in report as its own generated tool -- `report_sales_summary`,
`report_sales_invoice` -- whose arguments are the report's declared
parameters, required ones required in the tool schema. The answer is
deliberately not the REST document: on this wire a decimal is a JSON string,
so preformatted text alone cannot say what is a number, and an agent asked
for July's sales would have paged raw records and summed them itself --
unaudited, client-side, at whatever scale rounding it chose. The MCP document
pairs every detail cell's display text with the exact typed value, types each
column by reading back the typed table the workbook writer already ran on,
and keeps groups, spans, subtotals and report totals. Presentation -- page
footers, filenames, alignments -- stays behind. And every report build on
every channel now writes a `reports.render` event from the one service entry
they all share, the way `records.export` made browse export real: REST
preview, REST export, TUI preview and MCP name the channel, kind, principal,
report and row count, and a refused build writes nothing.

A concurrency token TIDE did not write is now a version the wire can say.
Adopted tables hold rows whose token column is NULL -- the reference XAF
store leaves exactly that behind until a row's first save -- and while the
service already compared an expected None as `IS NULL`, no `If-Match` value
ever matched, so such a row was permanently un-editable over REST and MCP
while the TUI edited it freely. Its `GET` now answers `ETag: "null"`,
`If-Match: "null"` (and the equivalent MCP `expected_version`) asserts
exactly that against an atomic `IS NULL` compare-and-swap, and the first
successful write heals the row to version 1. `None` keeps meaning "nothing
was supplied" at every precondition boundary; the assertion travels as its
own `NULL_VERSION` value. The commit no longer refuses the heal either: the
write assigns the system-owned token itself, so its stored NULL is not a
required-field violation, and the memory adapter learned the same
`or 0` arithmetic the SQL adapter always healed with.

An administration `PATCH` carrying `roles` and `enabled` together is now one
store transaction rather than two. Applied as two, the roles half landed
before the enabled half was refused by the last-administrator guard -- a
half-applied update reporting total failure, in the store that decides who
may administer. The identity store gained a combined `update_user` write
that `set_roles` and `set_enabled` now delegate to, and the guard decides
over the account's final state: an update is guarded exactly when it would
take an enabled administrator out of that set, whichever half does the
taking.

### Designers and Studio

Existing applications now have a headless DesignerService with typed property/
order commands, atomic in-memory batches, compiler validation, exact comment-
preserving diffs and bounded undo/redo. `tide designer preview` remains no-
write; the separate interactive `tide designer save` command binds approval to
the canonical project path, live base, candidate and diff before transactionally
replacing only approved YAML files and recording a receipt. Saves now retain an
OS-owned lock plus a durable phase journal until cleanup. The read-only
`tide designer recover --preview` command inspects actual hashes; explicitly
approved recovery either restores the original YAML set or finalizes an already
receipted save. See
[Designers and reporting](docs/DESIGNERS-AND-REPORTING.md).

The first visible TIDE Studio slice can now be opened with `tide studio`. It is
a separate Textual developer screen with an application/entity/view/report/
source tree, nested scalar property inspector, YAML source, compiler diagnostics
and exact unified-diff views. Editable scalar leaves use typed in-memory
Designer commands. Schema `Literal` values such as field type and Boolean
properties use generated selection controls. The YAML source is syntax-colored
through the `studio` extra, and `Ctrl+F` searches YAML, diff, or diagnostics
with highlighted next/previous matches. **Edit YAML** provides an explicit
expert buffer; `Ctrl+S` applies strict YAML to the in-memory candidate, `Esc`
cancels it, and semantic identity changes are refused. Container,
schema-version and semantic identity property rows remain locked. Apply, undo
and redo recompile the candidate without writing source or opening the
application database. **Save candidate** opens the exact diff and changed-file
review, requires the complete evidence-bound approval phrase, and only then
invokes the transactional YAML-only `DesignerSaveService`. Stale sources and
active/interrupted save locks fail closed with recovery-preview guidance. On
view documents, a resolved TUI structure panel now shows table/lookup columns
and form/inline left-right field tracks with their metadata origin. **Move up**
and **Move down** reorder fields within a track through atomic Designer
commands. Same-position **Swap left/right** controls preserve YAML group
boundaries, while an entity-field chooser can add local placements and
**Remove field** removes only the view placement. Inline membership updates its
table columns and editor layout atomically. Form/inline additions now use an
explicit destination-group selector; **Groups…** creates, renames, reorders,
and removes empty local groups without crossing collection sections. Every
operation immediately recompiles and refreshes the diff and preview. On
Windows, `start.bat studio` opens the bundled invoicing project directly.
Closing Studio discards only an unsaved candidate.

The first Studio tranche is now hardened: hidden-field behavior matches the
live browse/form runtime, compact terminals scroll instead of clipping tools,
and invalid view candidates retain an explanation while designer actions fail
closed.

Authoring metadata in an ordinary editor is now the documented path. The eight
exported JSON Schemas are checked in under `schemas/`, `.vscode/settings.json`
maps every application path to the right one, and any editor with JSON Schema
support can read the same files. Wiring it up found that the `transition` block
advertised `from` as a list while the loader also accepts a scalar — the
spelling both applications use — so an editor would have marked every action in
the repository invalid; the export now describes the accepted input. Three
tests hold it there: a checked-in schema must equal a fresh export, the
editor's globs must classify exactly what each `tide.yaml` declares, and every
checked-in document must validate against the schema it maps to.

Studio's own layout now fits the terminals the rest of the TUI is certified
for. Its view-structure table asked for a fixed 79 columns and was given ten
at 100×30, so every row of a browse view rendered as the same truncated
`Table c`; it now takes the columns that fit, most useful first — field name,
position, type, origin, label — and `Track` leaves the row for the heading
beside the table, where it names the selected field's track once instead of
repeating it down a contiguous run. Below 125 columns the table and its side
panel stack rather than splitting a pane too narrow for both. The action
toolbar is docked, so selecting a view no longer pushes Diagnostics, Edit YAML
and Save candidate past the bottom of the screen — which "compact terminals
scroll instead of clipping tools" above did not in fact cover, because a
toolbar is not content and two of those buttons have no key binding.

The view-structure table no longer settles for one column. Its fit is
scheduled with `call_after_refresh`, and a refresh is not a layout: the table
can be displayed and still measure zero, `view_field_columns(0)` returns the
one column that always survives, and the fit then compared that against a
table already holding exactly it and returned early -- so a width read too
early became the answer for the life of the selection. It now asks again, up
to four refreshes, and treats zero as "not yet" rather than as an answer.
Surfaced as a one-run-in-five flake at whichever certified size lost the race;
reproduced deterministically by forcing the first two measurements to zero.

That fit lands late by design, and landing late had a second consequence.
Repopulating the table re-highlights the field that was already highlighted,
and answering a highlight by writing its group into the add-target selector
took back the group a person had just chosen -- silently, because the Add
button stays enabled either way, so the field arrived in a group nobody asked
for. Highlighting a *different* field is the choice that retargets Add;
re-asserting the highlight already in place is not, and no longer does. Found
as a Windows CI failure reading `assert 'Invoice' == 'Totals'`, on a runner one
refresh slower than the test. Both halves of the rule are now pinned: the
retarget itself turned out to be observed by nothing, so the gate that keeps a
chosen group could have removed the retarget entirely with every studio test
still green.

The fit is now driven by the table rather than by the terminal. `Resize`
does not bubble, so an application handling the terminal's resize is told the
new terminal size and not the new table size, and the fit it scheduled
measured the table at the width it had before -- then found the columns it
wanted already in place and returned. Zero was read as "not yet"; a stale
positive width was taken for the answer, so narrowing a terminal left the
table declaring four columns needing 47 cells inside 35: the same
over-declared table the certified-size check exists to prevent, arrived at by
resizing rather than by starting there. The view-field table now reports its
own changes of width, which is the one report that cannot arrive early.

Studio sessions now reuse the compiled evaluation and semantic document index
for an unchanged candidate fingerprint. The cache is bounded by the same
history limit as undo/redo, candidate mutations refresh only the affected
state, and semantic identity changes still force a complete re-index. Repeated
panels and previews therefore no longer rematerialize the same temporary
project or reparse every YAML document.

### Databases and operations

Browser sessions are no longer a fact about one process. A managed database now
carries `tide_browser_session` and `tide_login_failure`, created by
`--create-schema` beside the query-cursor and action-audit tables, and the
password and development authenticators keep their sessions there: several TIDE
processes behind one address agree about who is signed in, and a restart does
not sign everybody out. Only the digest of a session identifier is stored, on
the same reasoning as the query cursors. The failed-login counters moved with
them, because a limit of five attempts counted per process is five attempts
*per process* -- a second worker silently doubled the budget for guessing a
password, and nothing said so. A legacy database gets neither table (TIDE may
not create one in a database it does not own) and keeps process-local sessions;
the startup banner now states which is in force. OIDC is deliberately excluded
and keeps its single-process constraint: its sessions hold the provider's
access and refresh tokens, which want encryption at rest before they want
sharing. **This adds two tables to the managed schema**; run `--create-schema`
once against an existing managed database, or `tide db diff` to see the
proposal.

Where browser sessions cannot be shared, only one process may serve. A managed
database carries `tide_server_lease`, and a server whose sessions stay in the
process that issued them -- `--auth oidc` always -- takes it at startup, renews
it while it runs, and releases it on the way out. A second one refuses to start
and names the incumbent. The lease expires on its own, so a server that was
killed rather than stopped blocks a restart for at most `--lease-ttl` seconds
(120 by default) instead of until somebody finds the row. Beside it, a
process-local session cookie now carries an opaque stamp naming its issuing
process, so a request that reaches a sibling is answered
`401 session_from_another_server` rather than the bare 401 that is
indistinguishable from an expired session. A shared deployment emits no stamp,
because there a session that cannot be found has genuinely expired.

Those several processes now have somewhere to stand. `--behind-tls-proxy`
declares that a reverse proxy terminates HTTPS in front of the server -- the one
thing TIDE could not work out for itself, and had been guessing wrongly in both
directions. A non-loopback bind was refused for want of a certificate such a
deployment does not have, and the arrangement that did start (bind loopback,
proxy on the same host) read the session cookie's `Secure` flag off that absent
certificate and issued the cookie without it, on a site whose address bar says
`https`. The declaration makes the cookie `__Host-tide_session`, allows a
routable bind without a certificate, requires `--mcp-resource-url` where `--mcp`
is used, and switches the API description off by default -- a loopback bind
stops meaning "only this machine" the moment something forwards to it. It
refuses `--ssl-certfile`, since HTTPS is terminated in one place, and
`--auth development`, which grants a browser session to whoever asks and had
only the bind address keeping it honest. Forwarded headers stay a separate
decision: `--forwarded-allow-ips` names the peers whose `X-Forwarded-*` headers
this server believes, as addresses or CIDR networks, and refuses the `*` uvicorn
would accept.

`tide run --database-env` selects a persistent SQLAlchemy repository using the
`TIDE_DATABASE_URL` environment variable. The first managed-database run may
add `--create-schema`; later runs omit it. Database URLs and credentials remain
outside application metadata and command output. `tide db check` (or
`start.bat check` on Windows) performs a read-only connectivity, schema,
durable-state, and SQL-policy acceptance check. See
[Microsoft SQL Server](docs/SQL-SERVER.md#run-the-tui-against-sql-server).

Path-based SQLite deployments can use `tide db backup` to create a verified,
non-overwriting online snapshot plus SHA-256 manifest and
`tide db verify-backup` to recheck it. SQL Server uses native DBA-managed
backup and a real isolated restore followed by `tide db check`; see the
[recovery runbook](docs/OPERATIONS.md#database-changes-and-recovery).

`tide db diff` adds a deterministic, read-only schema proposal for managed
databases and a no-DDL compatibility report for legacy mappings. It classifies
changes, fingerprints the result, recognizes compiler-validated explicit rename
declarations without guessing, and performs no DDL. Exact reviewed fingerprints
can produce a non-overwriting Alembic-compatible revision plus SHA-256 manifest;
the optional migration adapter verifies that artifact and renders dialect SQL
without a database connection. TIDE still cannot apply it. See
[Schema migrations](docs/MIGRATIONS.md).

`tide db inspect` proposes legacy application metadata from an existing schema:
one entity per table, every column mapped explicitly, foreign keys as
references. It is read-only — a test asserts no statement it issues begins with
`CREATE`, `ALTER`, `DROP`, `INSERT`, `UPDATE` or `DELETE` — writes reviewable
source files rather than hidden state, refuses to overwrite a previous run, and
reports what it could not map instead of guessing. A table with a composite or
absent primary key is named as skipped, with the reason. See
[Legacy databases](docs/LEGACY-DATABASES.md#adopting-an-existing-schema).

Proposed names are snake-cased: `SerialNo` becomes `serial_no`, and the physical
name stays in `column:`, which is what binds the field to the table. The name is
spent on the REST payload key, the MCP argument, the YAML you edit, and the
label — no proposed field declares one, so `humanize` derives it from the name,
and a name flattened to `serialno` reads `Serialno` on all four surfaces with
nothing downstream able to split it again. An acronym still reads poorly
(`UniqueID` labels as `Unique Id`) and is left to an explicit `label:`.
Everything derived from an entity name is split the same way, so a project no
longer holds two conventions at once: `legacy.EquipmentInstance` writes
`models/equipment_instance.yaml` and grants `legacy.equipment_instance.list`.
The heading over a generated form is humanized rather than snake-cased and
reads `Equipment Instance`, derived from the same name the compiler labels the
entity with, so a form cannot disagree with the navigation entry that opened
it. It was the last unsplit string in a generated project, and the only one no
terminal renders: a single group draws no heading in Textual, so the Web UI is
where it showed.
See [The names it chooses](docs/LEGACY-DATABASES.md#the-names-it-chooses).

A synthesized collection is declined, and named on stderr, when it would point an entity at itself, close a cycle, or put a record further from a list than hydration follows. Collections load eagerly with no cycle guard, and past `RelationshipLoadPlan.max_depth` the repository raises `RelationshipExpansionLimit` instead of truncating -- so one over-long chain returns an empty browse rather than a slow one. The reference itself always survives; only the turned-around collection is declined.

`--runnable` also turns every reference around: the entity a foreign key points
at gets a `collection`, an `inline_edit` view and a section on its form, so a
record shows what points at it. A table pointed at twice, or one pointing at
itself, keeps the key in the collection name. This is what makes an XPO-style
many-to-many table usable, since those carry their own surrogate key and map as
ordinary entities. References now ask for `editor: lookup`; the default select
loads the first 500 target rows and raised `InvalidSelectValueError` on a
stored key outside that window.

A Textual form declaring more than one collection used to crash with
`Tried to insert 2 widgets with the same ID 'collection-records'` — the screen
resolved one collection and the layout loop emitted a section per declaration.
For a while it rendered the one it supported, which meant the terminal and the
browser disagreed about what a record contains. **It now renders them all**:
each collection owns a pane — its table, its line editors, its drafts — with
widget ids that carry the collection name, and the one bar of line actions
acts on whichever collection has the focus, following that collection's
declared action order (a collection without `remove` never shows the button;
the bar holds the union of every pane's actions and toggles visibility,
because mounting buttons at runtime raced its own teardown). Save sweeps the
unapplied line edits of every pane, not just the focused one. Two latent
defects fell out of the generalization: `Add line` no longer injects a
`line_number` key into a child entity that never declared the field, and the
reference-option caches are keyed by target entity rather than field name, so
two collections sharing a field name aimed at different targets no longer
collide — which also means one query now serves every field pointing at the
same target. A two-collection fixture application exists precisely because
neither checked-in application declares two, which is why the suite pinned
the old behaviour as correct for a year of its life.

`--runnable` proposes the rest of an application, not just its metadata:
`expose` for the TUI, REST and MCP plus five permissions per entity, a
browse/edit/lookup view trio per entity with `lookup_view` wired on every
reference, and a security policy granting one role (`--role`, default
`operator`) everything declared. All three surfaces, because the Web UI is a
REST client and an application exposed only to the TUI renders empty. Without
it the proposal compiles and matches the database but no surface can open it —
the TUI refuses a model with no browse view. See
[Compiling is not running](docs/LEGACY-DATABASES.md#compiling-is-not-running).
An entity name now keeps the capitals its table name already had, so
`EquipmentInstance` no longer becomes `Equipmentinstance`.

Which tables to adopt is now a choice the command supports. `--table` and
`--exclude` take exact names or glob patterns, repeat, and match
case-insensitively and identically on every platform; `--list` reports what
each table would become and writes nothing. A `--table` pattern matching no
table stops the run before any file is written. Foreign keys are resolved
after every selected table has been planned, so a column pointing outside the
proposal keeps its physical mapping, loses only its reference, and is reported
— previously it became a reference to an entity that did not exist, and
`tide model validate` rejected the result the command had just called
complete. See
[Choosing which tables to adopt](docs/LEGACY-DATABASES.md#choosing-which-tables-to-adopt).

Two SQL Server spellings now map onto TIDE types. `money` and `smallmoney`
satisfy a `decimal` field at their fixed capacities of 19,4 and 10,4; before
this, any legacy table with a money column failed `validate_schema()` and the
application refused to start. A `uuid` field type maps to `UNIQUEIDENTIFIER` on
SQL Server and `CHAR(32)` on SQLite, so a GUID can be a primary key; TIDE
generates the value before the insert unless the field declares a
`server_default`, which leaves a legacy `NEWSEQUENTIALID()` column alone.

### Documentation and screenshots

The README shows all three visible surfaces rather than only the terminal:
browse, editor and lookup from the Textual client, browse and record editor
from the Web UI, the generated OpenAPI description, and Studio editing a view.

Every one of them is generated. `tools/capture_screenshots.py` drives the real
`TideApp` and `StudioApp` through the same headless pilot the Textual suites
use and exports the SVGs; `npm run screenshots` in `web/` stands up the server
the end-to-end journeys use, signs in through it, and writes the PNGs. The
first set, captured by hand in July, had no way to make another and had gone
six weeks stale. Neither command runs in CI: both write into the working tree.

Capturing the API description found that it could not be read in a browser
under the configuration the Web UI documentation describes, and for a while the
capture used a second server without browser security headers to work around
it. That is fixed below, and the second server is gone.

`tests/test_launcher_contracts.py` finds the Node scripts that compose a
`tide serve` by searching `web/` rather than by naming them, so the third one
was covered on arrival. It walks with `node_modules` pruned from the descent:
the design-sync setup leaves a junction inside it pointing back at `web/`, and
a recursive glob that filters the results instead of the walk recurses until
Windows refuses the path.

The Quick start opens one surface and finishes it, then names the others one
command at a time. It was six commands in a single block, two of which run
until stopped, so a reader pasting the block never reached the last two; the
fourth exited 1 without `TIDE_API_TOKEN`, which no document showed how to
produce on any platform but Windows; and the paragraph beneath it said that
command made the Web UI and MCP "available from the same process", when both
answer 404 until asked for with `--web-root` and `--mcp`. Four surfaces and
Studio are photographed directly above it, and exactly one of them had a
command that worked.

`docs/GETTING-STARTED.md` gives the Web UI a section of its own. It had none:
fifty lines covering sign-in, editing, lookups and report preview sat inside a
127-line section titled "Run REST and OpenAPI locally", so a reader scanning
the headings for the browser UI concluded it was not covered — on the one
surface a phone can run. Node moves from "optional, for the MCP Inspector" to a
stated requirement at the version the renderer needs, every first-run step says
what it should print, and a closing section names the failures worth
recognising rather than debugging. One of them had no written prerequisite
anywhere: `--auth local` reads an identity store and will not create one.

That refusal now names the command that does. `serve --auth local` and the four
`tide auth` subcommands that read a store they do not create all answered with
the path they could not find — the one thing the reader already knew — and the
remedy existed only inside `start.bat`. All five print it now, along with the
roles the application defines, since choosing a permission set for someone else
is not the error message's job. It appears only when the file is genuinely
absent: "create it" is wrong advice for a store that exists and failed to open
for some other reason. The subcommands are derived from the parser, so the
sixth is covered the day it arrives.

`tests/test_documentation.py` now checks the output a document promises against
the compiler that produces it, and pins which surfaces `serve` provides. The
command check beside it resolves every documented `tide` invocation against the
real parser and stayed green through all of the above, because nothing that was
wrong was wrong in the syntax.

### Not yet

Encrypted session state at rest (which is what OIDC needs before it can share a
store), session-key rotation, provider-wide logout, trusted reverse proxies,
richer report parameters/group bands, and broader lookup-query capabilities
remain roadmap work. `tide serve` still runs one uvicorn process: uvicorn wants
an import string rather than an application object to spawn workers itself, so
several processes behind a proxy is the shape that works today.

