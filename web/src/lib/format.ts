import { displayDuration, displayTime } from "@/lib/temporal"
import type {
  TidePresentationColumn,
  TidePresentationReference,
  TideRecord,
  TideSummaryValue,
} from "@/lib/contracts"

const SUMMARY_WORDS: Record<string, string> = {
  sum: "Sum",
  count: "Count",
  avg: "Avg",
  min: "Min",
  max: "Max",
}

export function summaryWord(functionName: string): string {
  // A server may know a function this bundle does not; its own name is a
  // better label than nothing.
  return SUMMARY_WORDS[functionName] ?? functionName
}

export function summaryText(
  // Optional because a count may be asked over the identity field, which
  // is not a column of the grid; a count never reads it anyway.
  column: TidePresentationColumn | undefined,
  summary: TideSummaryValue,
): string {
  if (summary.value === null || summary.value === undefined) {
    return "—"
  }
  if (summary.function === "count") {
    // A count is a number of values, never money -- the column's own
    // format would dress 9 up as 9.00.
    const count = Number(summary.value)
    return Number.isFinite(count)
      ? count.toLocaleString()
      : String(summary.value)
  }
  return column ? formatCellValue(column, summary.value) : String(summary.value)
}

export function formatCellValue(
  column: TidePresentationColumn,
  value: unknown,
  protectedFields: readonly string[] = [],
): string {
  if (protectedFields.includes(column.name)) {
    return "Protected"
  }
  if (value === null || value === undefined) {
    return ""
  }
  // A captioned code is shown as what it stands for. An uncaptioned one
  // is shown as itself: a legacy column holds values nobody wrote down,
  // and blanking one hides the only evidence that it is there.
  const caption = (column.values ?? []).find((item) => item.value === value)
  if (caption) {
    return caption.label
  }
  if (column.field_type === "file") {
    // A grid shows what the document is called. The key it is stored under
    // is the framework's business and says nothing to anyone reading a row.
    const attachment = value as { filename?: unknown }
    return typeof attachment?.filename === "string" ? attachment.filename : ""
  }
  if (column.field_type === "boolean") {
    return value ? "Yes" : "No"
  }
  if (column.field_type === "choice") {
    return humanize(String(value))
  }
  if (
    (column.field_type === "date" || column.field_type === "datetime") &&
    typeof value === "string"
  ) {
    return formatIsoDate(
      value,
      column.format_options?.display ??
        (column.field_type === "date"
          ? DEFAULT_DATE_PATTERN
          : DEFAULT_DATETIME_PATTERN),
    )
  }
  if (column.field_type === "time") {
    return displayTime(value)
  }
  if (column.field_type === "duration") {
    return displayDuration(value)
  }
  if (
    column.field_type === "decimal" ||
    column.field_type === "integer"
  ) {
    return formatExactNumber(
      String(value),
      column.format_options?.decimal_places,
      column.format_options?.thousands_separator ?? false,
    )
  }
  return String(value)
}

/**
 * Resolve one `display:` declaration against a record.
 *
 * A declaration is either the name of the field to show -- `display: number`,
 * `display: uniqueid` -- or a template of `{placeholders}`. Both formatters
 * below take the same declaration from the same manifest, and only one of
 * them used to know about the first form: a reference to an entity whose
 * display is a bare field name rendered the literal word `uniqueid` in every
 * picker. Both reference applications write `{braces}` or resolve through the
 * embedded envelope, so nothing exercised the other branch.
 */
function applyDisplayTemplate(template: string, record: TideRecord): string {
  if (!template.includes("{")) {
    return safeDisplayValue(record[template])
  }
  return template.replace(
    /\{([A-Za-z_][A-Za-z0-9_]*)\}/g,
    (_, field: string) => safeDisplayValue(record[field]),
  )
}

export function formatReferenceDisplay(
  reference: TidePresentationReference,
  record: TideRecord,
): string {
  return applyDisplayTemplate(reference.display_template, record)
}

export function formatRecordDisplay(
  template: string | null,
  record: TideRecord,
  identityField: string,
): string {
  if (!template) {
    return safeDisplayValue(record[identityField])
  }
  return applyDisplayTemplate(template, record)
}

export function humanize(value: string): string {
  return value
    .replace(/[_-]+/g, " ")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/\b\w/g, (character) => character.toUpperCase())
}

function formatExactNumber(
  raw: string,
  decimalPlaces: number | null | undefined,
  grouping: boolean,
): string {
  const match = /^(-?)(\d+)(?:\.(\d+))?$/.exec(raw)
  if (!match) {
    return raw
  }
  const [, sign, wholeRaw, fractionRaw = ""] = match
  const whole = grouping
    ? wholeRaw.replace(/\B(?=(\d{3})+(?!\d))/g, ",")
    : wholeRaw
  if (decimalPlaces === null || decimalPlaces === undefined) {
    return `${sign}${whole}${fractionRaw ? `.${fractionRaw}` : ""}`
  }
  const fraction = fractionRaw
    .padEnd(decimalPlaces, "0")
    .slice(0, decimalPlaces)
  return `${sign}${whole}${decimalPlaces ? `.${fraction}` : ""}`
}

/**
 * The patterns a value falls back to when nothing declared one.
 *
 * Shared rather than written twice: a browse column with no `display:` and a
 * timestamp the framework owns are both "nobody said, so the renderer
 * decides", and the two would drift the moment one of them was changed.
 */
export const DEFAULT_DATE_PATTERN = "%Y-%m-%d"
export const DEFAULT_DATETIME_PATTERN = "%Y-%m-%d %H:%M"

/** Render an ISO instant through a `%Y`-style pattern, or give it back. */
export function formatIsoDate(value: string, pattern: string): string {
  const match =
    /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?/.exec(
      value,
    )
  if (!match) {
    return value
  }
  const [, year, month, day, hour = "00", minute = "00", second = "00"] =
    match
  return pattern.replace(
    /%[YmdHMS]/g,
    (token) =>
      ({
        "%Y": year,
        "%m": month,
        "%d": day,
        "%H": hour,
        "%M": minute,
        "%S": second,
      })[token] ?? token,
  )
}

function safeDisplayValue(value: unknown): string {
  if (value === null || value === undefined) {
    return ""
  }
  if (typeof value === "boolean") {
    return value ? "Yes" : "No"
  }
  return String(value)
}
