// A form asks the server what else changes when a field a change rule
// watches does (`on_change`, POST /_tide/on-change): a choice the moment it
// is made, a typed value when the person leaves it -- never per keystroke --
// and only the latest question's answer lands.
import { useState } from "react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import { RecordFormEditor } from "@/components/record-form-editor"
import type { TideApi, TideChangeQuestion } from "@/lib/api"
import { ChangeHost } from "@/lib/change-rules"
import type { TideFormPresentation } from "@/lib/contracts"
import type { TideFormDraft } from "@/lib/form-draft"

afterEach(cleanup)

describe("a field a change rule watches", () => {
  it("asks when the person leaves a typed value, not while they type", async () => {
    const asked: TideChangeQuestion[] = []
    const user = userEvent.setup()
    renderForm(async (question) => {
      asked.push(question)
      return { total: "12.00" }
    })

    const fee = screen.getByLabelText(/^Course Fee/)
    await user.click(fee)
    await user.type(fee, "12")
    expect(asked).toEqual([])

    await user.tab()
    await waitFor(() =>
      expect(screen.getByLabelText(/^Total/)).toHaveValue("12.00"),
    )
    expect(asked).toEqual([
      {
        entity: "tp.Attendance",
        field: "course_fee",
        identity: 5,
        values: { course_fee: "12", total: null, active: false },
      },
    ])
  })

  it("asks nothing when the person leaves it as it was", async () => {
    const changeRules = vi.fn()
    const user = userEvent.setup()
    renderForm(changeRules)

    await user.click(screen.getByLabelText(/^Course Fee/))
    await user.tab()

    expect(changeRules).not.toHaveBeenCalled()
  })

  it("asks the moment a choice is made", async () => {
    const asked: TideChangeQuestion[] = []
    const user = userEvent.setup()
    renderForm(async (question) => {
      asked.push(question)
      return {}
    })

    await user.click(screen.getByRole("checkbox", { name: /^Active/ }))

    await waitFor(() => expect(asked).toHaveLength(1))
    expect(asked[0]).toMatchObject({ field: "active", values: { active: true } })
  })

  it("keeps the latest question's answer when an earlier one comes late", async () => {
    const answers: Array<(values: Record<string, unknown>) => void> = []
    const user = userEvent.setup()
    renderForm(
      () =>
        new Promise((resolve) => {
          answers.push(resolve)
        }),
    )

    const fee = screen.getByLabelText(/^Course Fee/)
    await user.click(fee)
    await user.type(fee, "1")
    await user.tab()
    // Leaving it wrote "1.00" back; a different amount is a second change.
    await user.clear(fee)
    await user.type(fee, "10")
    await user.tab()
    expect(answers).toHaveLength(2)

    answers[1]({ total: "10.00" })
    await waitFor(() =>
      expect(screen.getByLabelText(/^Total/)).toHaveValue("10.00"),
    )
    answers[0]({ total: "1.00" })
    await new Promise((resolve) => setTimeout(resolve, 20))
    expect(screen.getByLabelText(/^Total/)).toHaveValue("10.00")
  })
})

function renderForm(
  changeRules: (question: TideChangeQuestion) => Promise<Record<string, unknown>>,
) {
  const api = { changeRules } as unknown as TideApi
  function Host() {
    const [draft, setDraft] = useState<TideFormDraft>({
      course_fee: "",
      total: "",
      active: false,
    })
    return (
      <ChangeHost.Provider
        value={{ record: { entity: "tp.Attendance", identity: 5, form, draft } }}
      >
        <RecordFormEditor
          api={api}
          form={form}
          forms={{}}
          draft={draft}
          editableFields={new Set(["course_fee", "total", "active"])}
          errors={{}}
          disabled={false}
          onChange={(name, value) =>
            setDraft((current) => ({ ...current, [name]: value }))
          }
          onApplyValues={(values) =>
            setDraft((current) => ({ ...current, ...values }))
          }
        />
      </ChangeHost.Provider>
    )
  }
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <Host />
    </QueryClientProvider>,
  )
}

const baseField = {
  name: "",
  label: "",
  field_type: "decimal",
  alignment: "right",
  values: [],
  format: null,
  format_options: null,
  target_entity: null,
  reference: null,
  writable: true,
  lookup: null,
  required: false,
  help: null,
  max_length: null,
  choices: [],
  regex: null,
  numeric_mask: "0.00",
  precision: 10,
  scale: 2,
  minimum: null,
  maximum: null,
}

const form = {
  view: "tp.Attendance.edit",
  entity: "tp.Attendance",
  label: "Attendance",
  display_template: "id",
  fields: {
    course_fee: {
      ...baseField,
      name: "course_fee",
      label: "Course Fee",
      sets_off_rules: true,
    },
    total: { ...baseField, name: "total", label: "Total" },
    active: {
      ...baseField,
      name: "active",
      label: "Active",
      field_type: "boolean",
      alignment: "left",
      numeric_mask: null,
      precision: null,
      scale: null,
      sets_off_rules: true,
    },
  },
  sections: [
    {
      kind: "group",
      label: "Attendance",
      rows: [["course_fee", "total"], ["active"]],
      tab: null,
    },
  ],
  actions: [],
} as unknown as TideFormPresentation
