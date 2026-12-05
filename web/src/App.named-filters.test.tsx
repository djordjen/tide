import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeAll, expect, it, vi } from "vitest"

import App from "@/App"
import { TooltipProvider } from "@/components/ui/tooltip"
import { connectWithToken } from "@/test/connect"

/**
 * A view's named filter, from the browser's side of the wire.
 *
 * The manifest names the filter and says nothing of what it means -- the
 * expression is the server's. So the grid's part is small and exact: say
 * *which* filter, beside the view that declares it, on every request that
 * describes "the rows on screen": the page query and a funnel's list of
 * values. A request that chose no filter carries no such key at all.
 */

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn()
  Element.prototype.hasPointerCapture = vi.fn(() => false)
  Element.prototype.setPointerCapture = vi.fn()
  Element.prototype.releasePointerCapture = vi.fn()
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  window.localStorage.clear()
})

const CHOSEN = { view: "sales.Invoice.browse", name: "attention" }

it("asks for the chosen filter by name and sends no conditions for it", async () => {
  const server = stubServer()
  const user = userEvent.setup()
  renderApp()
  await connectWithToken(user)
  await screen.findByRole("row", { name: /INV-2026-0001/ })

  // Nothing chosen: the body is what it always was, without the key.
  expect(server.queries.at(-1)).toEqual({ filters: [], named: undefined })
  expect("named_filter" in server.bodies.at(-1)!).toBe(false)

  await user.click(screen.getByRole("button", { name: /All records/ }))
  await user.click(
    await screen.findByRole("menuitemradio", { name: "Needs attention" }),
  )

  // An `or` cannot be a list of conditions; it does not have to be. The
  // name is the whole of what the grid knows.
  await waitFor(() =>
    expect(server.queries.at(-1)).toEqual({ filters: [], named: CHOSEN }),
  )
})

it("draws a funnel's values from the filtered rows", async () => {
  const server = stubServer()
  const user = userEvent.setup()
  renderApp()
  await connectWithToken(user)
  await screen.findByRole("row", { name: /INV-2026-0001/ })
  await user.click(screen.getByRole("button", { name: /All records/ }))
  await user.click(
    await screen.findByRole("menuitemradio", { name: "Needs attention" }),
  )
  await waitFor(() => expect(server.queries.at(-1)?.named).toEqual(CHOSEN))

  await user.click(screen.getByRole("button", { name: "Filter Status" }))
  const popover = await screen.findByRole("dialog", { name: "Status values" })
  await within(popover).findByRole("checkbox", { name: "Draft" })

  expect(server.distincts).toEqual([
    { field: "status", filters: [], named_filter: CHOSEN },
  ])
})

it("returns to every row when the filter is put back to all", async () => {
  const server = stubServer()
  const user = userEvent.setup()
  renderApp()
  await connectWithToken(user)
  await screen.findByRole("row", { name: /INV-2026-0001/ })
  await user.click(screen.getByRole("button", { name: /All records/ }))
  await user.click(
    await screen.findByRole("menuitemradio", { name: "Needs attention" }),
  )
  await waitFor(() => expect(server.queries.at(-1)?.named).toEqual(CHOSEN))

  await user.click(screen.getByRole("button", { name: /Needs attention/ }))
  await user.click(
    await screen.findByRole("menuitemradio", { name: "All records" }),
  )

  // The unfiltered page is still fresh in the cache, so no new page query
  // proves anything here. A funnel always asks, and what it asks shows
  // whether the grid still thinks a filter is chosen.
  await screen.findByRole("button", { name: /All records/ })
  await user.click(screen.getByRole("button", { name: "Filter Status" }))
  const popover = await screen.findByRole("dialog", { name: "Status values" })
  await within(popover).findByRole("checkbox", { name: "Draft" })

  expect(server.distincts).toEqual([{ field: "status", filters: [] }])
})

interface CapturedQuery {
  filters: unknown[]
  named: unknown
}

function stubServer(): {
  queries: CapturedQuery[]
  bodies: Record<string, unknown>[]
  distincts: Record<string, unknown>[]
} {
  const queries: CapturedQuery[] = []
  const bodies: Record<string, unknown>[] = []
  const distincts: Record<string, unknown>[] = []
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url.endsWith("/_tide/browser-auth")) {
        return jsonResponse({
          enabled: false,
          mode: null,
          login_path: null,
          session_path: null,
          logout_path: null,
        })
      }
      if (url.endsWith("/_tide/session")) {
        return jsonResponse(session)
      }
      if (url.endsWith("/_tide/presentation")) {
        return jsonResponse(presentation)
      }
      if (url.endsWith("/invoices/_query")) {
        const body = JSON.parse(String(init?.body ?? "{}"))
        bodies.push(body)
        queries.push({ filters: body.filters ?? [], named: body.named_filter })
        return jsonResponse({
          records: [invoice],
          next_cursor: null,
          summaries: null,
        })
      }
      if (url.endsWith("/invoices/_distinct")) {
        const body = JSON.parse(String(init?.body ?? "{}"))
        distincts.push(body)
        return jsonResponse({
          field: body.field,
          values: [
            { value: "draft", display: null },
            { value: "posted", display: null },
          ],
          truncated: false,
        })
      }
      throw new Error(`Unexpected URL ${url}`)
    }),
  )
  return { queries, bodies, distincts }
}

function renderApp() {
  window.history.replaceState(null, "", "/?view=sales.Invoice.browse")
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <App />
      </TooltipProvider>
    </QueryClientProvider>,
  )
}

function jsonResponse(value: unknown): Response {
  return new Response(JSON.stringify(value), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  })
}

const invoice = {
  id: 1,
  number: "INV-2026-0001",
  status: "draft",
  _tide: {},
}

const numberColumn = {
  name: "number",
  label: "Number",
  field_type: "string",
  alignment: "left",
  format: null,
  format_options: null,
  target_entity: null,
  reference: null,
  values: [],
}

const statusColumn = {
  ...numberColumn,
  name: "status",
  label: "Status",
  field_type: "choice",
  values: [
    { value: "draft", label: "Draft" },
    { value: "posted", label: "Posted" },
  ],
}

const session = {
  wire_version: "0.1",
  application: "TIDE Invoicing",
  application_version: "0.1.0",
  schema_version: "0.1",
  authentication: "development-bearer",
  principal: "development:api",
  roles: ["sales_clerk"],
  reports: [],
  entities: {
    "sales.Invoice": {
      operations: ["list", "get"],
      draft_operations: [],
      readable_fields: ["id", "number", "status"],
      writable_fields: [],
      actions: [],
      audit: false,
    },
  },
}

const presentation = {
  wire_version: "0.1",
  application: "TIDE Invoicing",
  application_version: "0.1.0",
  schema_version: "0.1",
  principal: "development:api",
  navigation: [
    {
      label: "Sales",
      items: [
        {
          view: "sales.Invoice.browse",
          entity: "sales.Invoice",
          label: "Invoices",
        },
      ],
    },
  ],
  views: {
    "sales.Invoice.browse": {
      view: "sales.Invoice.browse",
      entity: "sales.Invoice",
      label: "Invoices",
      resource_path: "/api/v1/invoices",
      query_path: "/api/v1/invoices/_query",
      identity_field: "id",
      columns: [numberColumn, statusColumn],
      search_field: null,
      search_label: null,
      // A name and a label: the manifest no longer says what a filter means.
      named_filters: [{ name: "attention", label: "Needs attention" }],
      sortable_fields: [],
      filterable_fields: ["number", "status"],
      summaries: [],
      edit: "form",
      page_size: 25,
      operations: ["list", "get"],
      detail_view: null,
    },
  },
  forms: {},
}
