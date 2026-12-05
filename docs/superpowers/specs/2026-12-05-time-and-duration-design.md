# `time` and `duration` field types

Second slice of the Training Planner pilot set (ruling 2026-12-05).

## The gap

XPO stores a .NET `TimeSpan` as a `float` of seconds. Training Planner has ten
such columns: course-period start and end times (a time of day) and reminder
intervals (a length of time). TIDE has neither type, and the inspector
proposes a float column as a precision-less `decimal`, so a period starting
at 09:00 shows as `32400`.

## The two types

| | `time` | `duration` |
|---|---|---|
| Python value | `datetime.time` | `datetime.timedelta` |
| Wire | `"09:00:00"` (ISO 8601) | `"PT1H30M"` (ISO 8601); `"01:30:00"` and a number of seconds are also accepted on input |
| Shown as | `09:00` (`09:00:05` when seconds are not zero) | `1:30` (`1:30:05`, `-0:15`) |
| Managed column | `TIME` | `FLOAT` of seconds |
| Legacy float column | `stored_as: seconds` | always seconds; nothing to declare |
| Sort and range filter | yes | yes |
| Summaries | no | no (a sum of durations is plausible later) |

`stored_as: seconds` is the one new field attribute. It is valid only on a
`time` field (`TIDE295` otherwise) and means the column holds seconds since
midnight. A `duration` has no portable native column type -- SQL Server has
no interval, and SQLAlchemy's emulation is a datetime offset from the epoch --
so it is seconds everywhere, which is also exactly what XPO wrote.

Both conversions live in SQLAlchemy type decorators over `Float`, so
`validate_schema()` accepts the owning application's float column and every
read and write converts at the adapter boundary. Nothing above the repository
sees a number.

## No `float` type

The gap note asked for a plain `float` "for the remainder", but it counts ten
float columns and ten `TimeSpan` columns: there is no remainder. A float type
would also be the first inexact number in a model whose stated rule is exact
decimals end to end. Not built; revisit against a schema that needs it.

## Deliberate outs

- Expression literals (`time('09:00')`); the types compare with their own
  kind and with null, nothing more.
- Summaries over durations.
- Inspector guessing: a float column cannot be told from a number. The XPO
  preset slice may hint; this slice changes a field by hand.
- Time zones: a `time` is a wall-clock time with no zone, as `TimeSpan` is.

## Tests

`tests/test_field_type_coverage.py` derives its cases from
`SCALAR_FIELD_TYPES`, so both types are driven through every dispatching
layer by the existing suite once its two tables name them. Added beyond it:
the seconds round trip against a float column on both dialects, `TIDE295`,
display and parsing in both renderers, range filtering.
