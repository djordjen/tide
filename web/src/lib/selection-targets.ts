// The selected rows as the set-shaped doors take them -- mass update and an
// action over a selection -- each asserting the version it was loaded at.
import type { TideMassUpdateTarget, TideRecord } from "@/lib/contracts"

/** A selected row refused before anything was sent. */
export interface UnsentRefusal {
  identity: number | string
  status: "refused"
  code: string
  message: string
  issues: []
  notices: []
  version: null
}

export function selectionTargets(
  records: readonly TideRecord[],
  selected: ReadonlySet<string>,
  identityField: string,
  versionField: string | null,
  identities?: ReadonlySet<string>,
): { targets: TideMassUpdateTarget[]; unreadable: UnsentRefusal[] } {
  const targets: TideMassUpdateTarget[] = []
  const unreadable: UnsentRefusal[] = []
  for (const record of records) {
    const identity = record[identityField] as number | string
    if (!selected.has(String(identity))) {
      continue
    }
    if (identities && !identities.has(String(identity))) {
      continue
    }
    if (versionField === null) {
      targets.push({ identity })
      continue
    }
    const token = record[versionField]
    if (typeof token === "number") {
      targets.push({ identity, version: token })
    } else if (token === null || token === undefined) {
      // An adopted row whose token was never written: assert exactly
      // that, and the successful write heals it.
      targets.push({ identity, version: "null" })
    } else {
      // A token a field policy withheld cannot be asserted; refusing the
      // row here is honest, guessing a version is not.
      unreadable.push({
        identity,
        status: "refused",
        code: "version_unreadable",
        message: "the record's version is not readable here",
        issues: [],
        notices: [],
        version: null,
      })
    }
  }
  return { targets, unreadable }
}

/** The rows refused only by warnings, which an acknowledgement may let through. */
export function warningOnlyRefusals<
  Outcome extends {
    code: string | null
    issues: { severity: string; message: string; rule: string }[]
  },
>(refusals: readonly Outcome[]): Outcome[] {
  return refusals.filter(
    (outcome) =>
      outcome.code === "validation_failed" &&
      outcome.issues.length > 0 &&
      outcome.issues.every((issue) => issue.severity === "warning"),
  )
}
