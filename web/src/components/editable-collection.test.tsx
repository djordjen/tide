import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, render, screen } from "@testing-library/react"
import { afterEach, describe, expect, it } from "vitest"

import { EditableCollection } from "@/components/editable-collection"
import { TooltipProvider } from "@/components/ui/tooltip"
import type { TideApi } from "@/lib/api"
import type {
  TidePresentationFormCollection,
  TidePresentationFormField,
} from "@/lib/contracts"

afterEach(cleanup)

describe("a collection widget that knows no application", () => {
  it("names the rows the manifest labels, not invoice lines", () => {
    renderCollection([])

    expect(screen.getByText("Stops")).toBeDefined()
    expect(document.body.textContent).not.toContain("invoice")
    expect(document.body.textContent).not.toContain("line item")
  })

  it("invites the first row instead of shrugging at the emptiness", () => {
    renderCollection([])

    // An empty screen is an invitation to act: the state names the control
    // that resolves it, in the manifest's own words.
    expect(
      screen.getByText("No Stops yet — Add Stop starts one."),
    ).toBeDefined()
  })

  it("labels each row control with the record the manifest names", () => {
    renderCollection([{ id: 1, position: "1" }])

    expect(screen.getByRole("button", { name: "Add Stop" })).toBeDefined()
    expect(screen.getByRole("button", { name: "Apply Stop" })).toBeDefined()
    expect(screen.getByRole("button", { name: "Remove Stop" })).toBeDefined()
  })

  it("keeps the row controls above the rows they act on", () => {
    // Below the table they sit under an editor card that changes height with
    // every row selected, so the control you want is somewhere new each time.
    // Above it, they are where they were when you last used them -- and on a
    // phone they are on the screen at all.
    renderCollection([
      { id: 1, position: "1" },
      { id: 2, position: "2" },
    ])

    const add = screen.getByRole("button", { name: "Add Stop" })
    const table = screen.getByRole("table")
    expect(
      add.compareDocumentPosition(table) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
  })

  it("says which row the editor below the table is editing", () => {
    renderCollection([
      { id: 1, position: "1" },
      { id: 2, position: "2" },
    ])

    // The editor edits the highlighted row, and its heading says so even
    // when the highlight has scrolled away.
    expect(
      screen.getByRole("heading", { name: "Stop · row 1 of 2" }),
    ).toBeDefined()
  })

  it("closes a field the selected row's own lock holds, on that row only", () => {
    // The server names a stored line's locked fields beside it; the editor
    // shows that row's value as read-only and leaves every other row open.
    renderCollection([
      { id: 1, position: "1", _tide: { locked_fields: ["position"] } },
    ])
    expect(
      screen.getByRole("heading", { name: "Stop · row 1 of 1" }),
    ).toBeDefined()
    expect(screen.queryByLabelText("Position")).toBeNull()
    cleanup()

    renderCollection([{ id: 2, position: "2" }])
    expect(screen.getByLabelText("Position")).toBeDefined()
  })
})

function renderCollection(rows: Array<Record<string, unknown>>) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <TooltipProvider>
        <EditableCollection
          api={{} as TideApi}
          section={stops}
          forms={{}}
          rows={rows}
          errors={rows.map(() => ({}))}
          editable
          disabled={false}
          onRowsChange={() => {}}
          onErrorsChange={() => {}}
        />
      </TooltipProvider>
    </QueryClientProvider>,
  )
}

const positionField: TidePresentationFormField = {
  name: "position",
  label: "Position",
  field_type: "integer",
  alignment: "right",
  values: [],
  format: null,
  format_options: null,
  target_entity: null,
  reference: null,
  writable: true,
  required: false,
  help: null,
  max_length: null,
  choices: [],
  regex: null,
  numeric_mask: null,
  precision: null,
  scale: null,
  minimum: null,
  maximum: null,
  has_default: false,
  default_value: null,
}

const stops: TidePresentationFormCollection = {
  kind: "collection",
  name: "stops",
  label: "Stops",
  record_label: "Stop",
  entity: "logistics.ShipmentStop",
  view: "logistics.ShipmentStop.inline",
  identity_field: "id",
  sequence_field: "position",
  columns: [
    {
      name: "position",
      label: "Position",
      alignment: "right",
      field_type: "integer",
      values: [],
      format: null,
      format_options: null,
      target_entity: null,
      reference: null,
    },
  ],
  fields: { position: positionField },
  groups: [
    { kind: "group", label: "Stop", rows: [["position"]], tab: null },
  ],
  actions: ["add", "apply", "remove"],
  draft_operations: ["create", "update"],
  writable: true,
  tab: null,
}
