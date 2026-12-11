import { createContext, useCallback, useContext, useEffect, useRef } from "react"

import type { TideApi, TideChangeQuestion } from "@/lib/api"
import type {
  TideFormPresentation,
  TidePresentationFormField,
} from "@/lib/contracts"
import {
  changeRuleDraft,
  draftValues,
  type TideFormDraft,
} from "@/lib/form-draft"

/**
 * The record a form's change rules (`on_change`) run over and, inside a
 * line editor, which of its lines is being edited.
 *
 * A field that sets a rule off asks the server what else changes
 * (`POST /_tide/on-change`): the record as the form holds it, laid over the
 * stored one its key names or over what a new one starts with. A line's
 * rules read their owner as edited, so a line asks through its owner. The
 * save works the same rules out again, so an answer that never arrives
 * costs the person a preview, never a value.
 */
export interface TideChangeHost {
  record?: {
    entity: string
    /** The stored record's key; absent while creating. */
    identity?: unknown
    form: TideFormPresentation
    draft: TideFormDraft
  }
  line?: {
    collection: string
    /** Which row is in the editor: an answer about another is dropped. */
    index: number
    /** The stored line's key, so the server reads the rest of it. */
    key?: { field: string; value: unknown }
  }
}

export const ChangeHost = createContext<TideChangeHost>({})

/**
 * Whether a field's control is a choice, asked about the moment it
 * changes. A typed field is asked about when the person leaves it: asking
 * on every keystroke would answer for numbers nobody meant.
 */
export function asksOnChange(field: TidePresentationFormField): boolean {
  return (
    field.field_type === "reference" ||
    field.field_type === "boolean" ||
    field.field_type === "file" ||
    field.choices.length > 0
  )
}

/**
 * Ask the server what else a record changes to, now `name` has, and hand
 * the answer -- as draft values of the fields this form shows -- to
 * `apply`. Only the latest question is answered: an answer overtaken by a
 * later edit, or meant for a line no longer in the editor, is dropped.
 */
export function useChangeRules(
  api: TideApi,
  form: TideFormPresentation,
  apply: (values: Record<string, unknown>) => void,
): (name: string, draft: TideFormDraft) => void {
  const host = useContext(ChangeHost)
  const latest = useRef({ host, apply, asked: 0 })
  useEffect(() => {
    latest.current.host = host
    latest.current.apply = apply
  })
  return useCallback(
    (name: string, draft: TideFormDraft) => {
      const record = host.record
      if (!record || !form.fields[name]?.sets_off_rules) {
        return
      }
      const line = host.line
      const question: TideChangeQuestion = line
        ? {
            entity: record.entity,
            field: name,
            values: changeRuleDraft(record.form, record.draft),
            identity: record.identity,
            collection: line.collection,
            line: {
              ...(line.key ? { [line.key.field]: line.key.value } : {}),
              ...changeRuleDraft(form, draft),
            },
          }
        : {
            entity: record.entity,
            field: name,
            values: changeRuleDraft(form, draft),
            identity: record.identity,
          }
      const asked = ++latest.current.asked
      api.changeRules(question).then(
        (values) => {
          const current = latest.current
          if (
            current.asked !== asked ||
            current.host.line?.index !== line?.index
          ) {
            return
          }
          const shown = draftValues(form, values)
          if (Object.keys(shown).length > 0) {
            // The answer can beat the render that holds the edit it answers,
            // and a host that merges into the rows it last rendered would
            // then undo the edit: the field asked about travels with it.
            current.apply({ [name]: draft[name], ...shown })
          }
        },
        () => {
          // Nothing is lost: the save works the rules out and names
          // whatever cannot be.
        },
      )
    },
    [api, form, host],
  )
}
