import { createContext } from "react"

import type {
  TideFormPresentation,
  TidePresentationLookup,
  TideRecord,
} from "@/lib/contracts"
import { draftWireValue, type TideFormDraft } from "@/lib/form-draft"

/** A record being edited: its form, what the form holds, what was read. */
export interface TideLookupHolder {
  form: TideFormPresentation
  draft: TideFormDraft
  /** The record as read; absent while creating. */
  stored?: TideRecord
}

/**
 * Where a picker's filter may read the record it serves (`$this`).
 *
 * `record` is the record a form edits, for a field the form does not show.
 * `owner` is set for a line whose filter reads through its owner: the
 * owner's form and draft, so the line is offered by the owner as edited.
 * A form opened inside a picker (creating a target) starts a new scope.
 */
export interface TideLookupScope {
  record?: TideLookupHolder
  owner?: TideLookupHolder & { field: string }
}

export const LookupScope = createContext<TideLookupScope>({})

/**
 * The values a dependent picker hands over beside its edge.
 *
 * For each path the manifest lists, the record's value of its first field,
 * typed as a save would send it; the server walks the rest of the path, as
 * the reader. A line whose path runs through its owner hands over the
 * owner's next field instead (`course.course_type`), read off the owner's
 * draft -- the course being edited, not the stored one. Undefined when the
 * filter reads nothing of the record, so the body says nothing either.
 */
export function lookupThisValues(
  lookup: TidePresentationLookup,
  form: TideFormPresentation,
  draft: TideFormDraft,
  scope: TideLookupScope,
): Record<string, unknown> | undefined {
  const paths = lookup.this ?? []
  if (paths.length === 0) {
    return undefined
  }
  const values: Record<string, unknown> = {}
  for (const path of paths) {
    const [head, next] = path.split(".")
    const owner = scope.owner
    if (owner && head === owner.field && next !== undefined) {
      values[`${head}.${next}`] = heldValue(owner, next)
    } else {
      values[head] = heldValue(
        { form, draft, stored: scope.record?.stored },
        head,
      )
    }
  }
  return values
}

function heldValue(holder: TideLookupHolder, name: string): unknown {
  const field = holder.form.fields[name]
  if (field && name in holder.draft) {
    return draftWireValue(field, holder.draft[name])
  }
  // A line's draft is the row it read, so a field its editor does not
  // show is still in it; a record's draft holds only its form's fields.
  if (name in holder.draft) {
    return holder.draft[name] ?? null
  }
  return holder.stored?.[name] ?? null
}
