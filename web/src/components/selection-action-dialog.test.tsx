// One action on each selected row, answered row by row (ruled "S1 A, S2 A"):
// the dialog asks the declared question and the parameters once, sends the
// rows with the versions they were loaded at, names every refused row, and
// offers an amber second chance to the rows only warnings refused -- as a
// new request with a fresh key.
import { cleanup, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import { SelectionActionDialog } from "@/components/selection-action-dialog"
import type { TideApi } from "@/lib/api"
import type {
  TideActionSelectionResult,
  TideBrowsePresentation,
  TideBrowseSelectionAction,
  TideRecord,
} from "@/lib/contracts"

afterEach(cleanup)

const view = {
  view: "sales.Invoice.browse",
  entity: "sales.Invoice",
  label: "Invoices",
  identity_field: "id",
  columns: [{ name: "number", label: "Number", field_type: "string" }],
} as unknown as TideBrowsePresentation

const post: TideBrowseSelectionAction = {
  name: "post",
  label: "Post",
  path: "/api/v1/invoices/_actions/post",
  idempotent: true,
  confirm: null,
  parameters: [
    { name: "occurred_at", label: "Occurred At", type: "datetime", required: false },
  ],
  version_field: "version",
  limit: 1000,
}

const records: TideRecord[] = [
  { id: 1, number: "INV-1", version: 3 },
  { id: 2, number: "INV-2", version: null },
  { id: 3, number: "INV-3", version: 7 },
]

function renderDialog(
  execute: (...parameters: unknown[]) => Promise<TideActionSelectionResult>,
  action: TideBrowseSelectionAction = post,
  selected: ReadonlySet<string> = new Set(["1", "2"]),
) {
  const onExecuted = vi.fn()
  render(
    <SelectionActionDialog
      api={{ executeActionSelection: execute } as unknown as TideApi}
      view={view}
      action={action}
      records={records}
      selected={selected}
      onClose={vi.fn()}
      onExecuted={onExecuted}
    />,
  )
  return { onExecuted }
}

function outcome(
  identity: number,
  status: "executed" | "refused",
  extra: Partial<TideActionSelectionResult["outcomes"][number]> = {},
) {
  return {
    identity,
    status,
    code: null,
    message: null,
    issues: [],
    notices: [],
    version: status === "executed" ? 4 : null,
    ...extra,
  }
}

describe("SelectionActionDialog", () => {
  it("runs the action on the selected rows with the versions they were loaded at", async () => {
    const user = userEvent.setup()
    const execute = vi.fn(async () => ({
      outcomes: [outcome(1, "executed"), outcome(2, "executed")],
      executed: 2,
      refused: 0,
    }))
    const { onExecuted } = renderDialog(execute)

    // An optional-only action asks for nothing: its parameter stays a
    // programmatic door, as on the record page.
    expect(screen.queryByLabelText("Occurred At")).toBeNull()
    await user.click(screen.getByRole("button", { name: "Post 2" }))

    expect(execute).toHaveBeenCalledTimes(1)
    const [action, targets, parameters, key, acknowledge] = execute.mock
      .calls[0] as unknown[]
    expect(action).toBe(post)
    expect(targets).toEqual([
      { identity: 1, version: 3 },
      { identity: 2, version: "null" },
    ])
    expect(parameters).toEqual({})
    expect(String(key)).toMatch(/^web:/)
    expect(acknowledge).toEqual([])
    expect(await screen.findByText("Post ran on 2 of 2 records.")).toBeTruthy()
    expect(onExecuted).toHaveBeenCalled()
  })

  it("asks the declared question and the required parameters once for the set", async () => {
    const user = userEvent.setup()
    const execute = vi.fn(async () => ({
      outcomes: [outcome(1, "executed")],
      executed: 1,
      refused: 0,
    }))
    renderDialog(
      execute,
      {
        ...post,
        name: "void",
        label: "Void",
        confirm: "Voiding cancels the invoice for good.",
        parameters: [
          { name: "reason", label: "Reason", type: "string", required: true },
        ],
      },
      new Set(["1"]),
    )

    expect(screen.getByText("Voiding cancels the invoice for good.")).toBeTruthy()
    const run = screen.getByRole("button", { name: "Void 1" })
    expect((run as HTMLButtonElement).disabled).toBe(true)
    await user.type(screen.getByLabelText("Reason"), "Duplicate")
    await user.click(run)

    expect((execute.mock.calls[0] as unknown[])[2]).toEqual({ reason: "Duplicate" })
  })

  it("names every refused row, and lets the warned ones run anyway as a new request", async () => {
    const user = userEvent.setup()
    const execute = vi
      .fn()
      .mockResolvedValueOnce({
        outcomes: [
          outcome(1, "refused", {
            code: "action_disabled",
            message: "action sales.Invoice.post is disabled",
          }),
          outcome(2, "refused", {
            code: "validation_failed",
            message: "validation failed",
            issues: [
              {
                rule: "unusual_quantity",
                message: "The line quantity is unusually large.",
                fields: [],
                severity: "warning",
              },
            ],
          }),
        ],
        executed: 0,
        refused: 2,
      })
      .mockResolvedValueOnce({
        outcomes: [outcome(2, "executed")],
        executed: 1,
        refused: 0,
      })
    renderDialog(execute)

    await user.click(screen.getByRole("button", { name: "Post 2" }))

    expect(await screen.findByText("Post ran on 0 of 2 records.")).toBeTruthy()
    const refusals = screen.getAllByTestId("selection-action-refusal")
    expect(refusals.map((item) => item.textContent)).toEqual([
      "INV-1 action sales.Invoice.post is disabled",
      "INV-2 validation failed",
    ])
    expect(screen.getByText("The line quantity is unusually large.")).toBeTruthy()

    await user.click(screen.getByRole("button", { name: "Run anyway" }))

    const [first, second] = execute.mock.calls as unknown[][]
    expect(second[1]).toEqual([{ identity: 2, version: "null" }])
    expect(second[4]).toEqual(["unusual_quantity"])
    expect(second[3]).not.toEqual(first[3])
    expect(await screen.findByText("Post ran on 1 of 2 records.")).toBeTruthy()
    expect(
      screen
        .getAllByTestId("selection-action-refusal")
        .map((item) => item.textContent),
    ).toEqual(["INV-1 action sales.Invoice.post is disabled"])
  })
})
