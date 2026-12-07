import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query"
import { cleanup, render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeAll, expect, it, vi } from "vitest"

import App from "@/App"
import { TooltipProvider } from "@/components/ui/tooltip"
import { connectWithToken } from "@/test/connect"

/**
 * A form section over an associated collection: the customer's invoices.
 *
 * The rows are not part of the customer, so they never ride on its record
 * and never on its save. The tab reads them through the invoice list's own
 * query with the related edge -- the owner, the collection, the identity --
 * and sorts, filters and pages them on the server like any list. A row is
 * an invoice, opened as one: in place while the customer is only being
 * read, in a new tab while it is being edited, so a draft is never lost to
 * a side trip.
 */

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn()
  Element.prototype.hasPointerCapture = vi.fn(() => false)
  Element.prototype.setPointerCapture = vi.fn()
  Element.prototype.releasePointerCapture = vi.fn()
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  focusManager.setFocused(undefined)
  window.localStorage.clear()
})

// The identity travels as the address bar spells the open record; the
// server types it by the owner's key, as it does a direct read's path.
const EDGE = { entity: "crm.Customer", field: "invoices", identity: "4" }

it("lists the customer's invoices through the invoice query, with the edge", async () => {
  const server = stubServer({ writable: [] })
  const user = userEvent.setup()
  renderApp()
  await connectWithToken(user)
  await openCustomer(user)

  const panel = await invoicesPanel()
  expect(
    await within(panel).findByRole("row", { name: /INV-2026-0001/ }),
  ).toBeInTheDocument()
  expect(within(panel).getByRole("row", { name: /INV-2026-0002/ }))
    .toBeInTheDocument()
  // The browse's columns minus the customer the list is already inside.
  expect(
    within(panel)
      .getAllByRole("columnheader")
      .map((header) => header.textContent),
  ).toEqual(expect.arrayContaining(["Number", "Status", "Total"]))

  // One ask, the section's own page, the edge naming whose rows they are.
  expect(server.related).toHaveLength(1)
  expect(server.related[0]).toEqual({
    filters: [],
    sort: [],
    limit: 10,
    cursor: null,
    related: EDGE,
  })
  // The record itself was read once and carried no invoices.
  expect(server.customerReads).toBe(1)
})

it("sorts and filters the invoices on the server, the edge on every ask", async () => {
  const server = stubServer({ writable: [] })
  const user = userEvent.setup()
  renderApp()
  await connectWithToken(user)
  await openCustomer(user)
  const panel = await invoicesPanel()
  await within(panel).findByRole("row", { name: /INV-2026-0001/ })

  await user.click(within(panel).getByRole("button", { name: "Number" }))
  await waitFor(() =>
    expect(server.related.at(-1)?.sort).toEqual([
      { field: "number", descending: false },
    ]),
  )
  expect(server.related.at(-1)?.related).toEqual(EDGE)

  await user.click(within(panel).getByRole("button", { name: "Filter Status" }))
  const popover = await screen.findByRole("dialog", { name: "Status values" })
  // The funnel's list is drawn from this customer's invoices, not every
  // invoice there is.
  expect(server.distincts.at(-1)).toEqual({
    field: "status",
    filters: [],
    related: EDGE,
  })
  await user.click(within(popover).getByRole("checkbox", { name: "Select all" }))
  await user.click(within(popover).getByRole("checkbox", { name: "Draft" }))
  await user.click(within(popover).getByRole("button", { name: "Apply" }))

  await waitFor(() =>
    expect(server.related.at(-1)?.filters).toEqual([
      { field: "status", operator: "in", value: ["draft"] },
    ]),
  )
  expect(server.related.at(-1)?.related).toEqual(EDGE)
  expect(server.related.at(-1)?.sort).toEqual([
    { field: "number", descending: false },
  ])
})

it("pages the invoices with the server's cursor, the edge still riding", async () => {
  const server = stubServer({ writable: [], paged: true })
  const user = userEvent.setup()
  renderApp()
  await connectWithToken(user)
  await openCustomer(user)
  const panel = await invoicesPanel()

  // The grid asks for the next page as the end of the loaded rows comes
  // into view -- with two rows, at once.
  expect(
    await within(panel).findByRole("row", { name: /INV-2026-0003/ }),
  ).toBeInTheDocument()
  expect(server.related.map((body) => body.cursor)).toEqual([null, "page-2"])
  expect(server.related.every((body) => body.limit === 10)).toBe(true)
  expect(
    server.related.every(
      (body) => JSON.stringify(body.related) === JSON.stringify(EDGE),
    ),
  ).toBe(true)
  expect(within(panel).getByText("All matching records loaded"))
    .toBeInTheDocument()
})

it("says an owner with no invoices has none, not that a search missed", async () => {
  stubServer({ writable: [], invoices: [] })
  const user = userEvent.setup()
  renderApp()
  await connectWithToken(user)
  await openCustomer(user)
  const panel = await invoicesPanel()

  // Not a search that missed: there is no search box here to change.
  expect(await within(panel).findByText("No Invoices")).toBeInTheDocument()
  expect(within(panel).queryByText(/search text/)).toBeNull()
})

it("asks again when the person comes back to the tab", async () => {
  // An invoice opened from an edited customer is edited in a tab of its
  // own; the list must not go on showing it as it was.
  const server = stubServer({ writable: ["name"] })
  const user = userEvent.setup()
  renderApp()
  await connectWithToken(user)
  await openCustomer(user)
  const panel = await invoicesPanel()
  await within(panel).findByRole("row", { name: /INV-2026-0001/ })
  expect(server.related).toHaveLength(1)

  focusManager.setFocused(false)
  focusManager.setFocused(true)

  await waitFor(() => expect(server.related).toHaveLength(2))
  expect(server.related[1].related).toEqual(EDGE)
})

it("opens an invoice in place from a customer being read, and Close walks back", async () => {
  stubServer({ writable: [] })
  const user = userEvent.setup()
  const opened = vi.spyOn(window, "open").mockImplementation(() => null)
  renderApp()
  await connectWithToken(user)
  await openCustomer(user)
  const panel = await invoicesPanel()

  await user.dblClick(
    await within(panel).findByRole("row", { name: /INV-2026-0001/ }),
  )

  expect(
    await screen.findByRole("heading", { name: "Invoice — INV-2026-0001" }),
  ).toBeInTheDocument()
  expect(opened).not.toHaveBeenCalled()
  await user.click(screen.getByRole("button", { name: "Close" }))
  expect(
    await screen.findByRole("heading", { name: "Customer — ADRIA" }),
  ).toBeInTheDocument()
})

it("opens an invoice in a new tab from a customer being edited", async () => {
  stubServer({ writable: ["name"] })
  const user = userEvent.setup()
  const opened = vi.spyOn(window, "open").mockImplementation(() => null)
  renderApp()
  await connectWithToken(user)
  await openCustomer(user)
  const panel = await invoicesPanel()

  await user.dblClick(
    await within(panel).findByRole("row", { name: /INV-2026-0001/ }),
  )

  expect(opened).toHaveBeenCalledWith(
    "?view=sales.Invoice.browse&record=1",
    "_blank",
    "noopener",
  )
  // The customer stays where it was, draft and all.
  expect(
    screen.getByRole("heading", { name: "Customer — ADRIA" }),
  ).toBeInTheDocument()
})

it("never sends the invoices with the customer's save", async () => {
  const server = stubServer({ writable: ["name"] })
  const user = userEvent.setup()
  renderApp()
  await connectWithToken(user)
  await openCustomer(user)
  const panel = await invoicesPanel()
  await within(panel).findByRole("row", { name: /INV-2026-0001/ })

  const name = screen.getByLabelText(/^Name/)
  await user.clear(name)
  await user.type(name, "Adria Group")
  await user.click(screen.getByRole("button", { name: "Save" }))

  await waitFor(() => expect(server.patches).toHaveLength(1))
  expect(server.patches[0]).toEqual({ name: "Adria Group" })
})

it("has no invoices tab on a customer not yet saved", async () => {
  const server = stubServer({ writable: ["code", "name"] })
  const user = userEvent.setup()
  renderApp()
  await connectWithToken(user)
  await screen.findByRole("row", { name: /ADRIA/ })

  await user.click(screen.getByRole("button", { name: "New" }))
  await screen.findByRole("heading", { name: "New Customer" })

  // There is no owner to name yet, so there is nothing to list.
  expect(screen.queryByRole("tab", { name: "Invoices" })).toBeNull()
  expect(server.related).toHaveLength(0)
})

async function openCustomer(user: ReturnType<typeof userEvent.setup>) {
  await user.dblClick(await screen.findByRole("row", { name: /ADRIA/ }))
  await screen.findByRole("heading", { name: "Customer — ADRIA" })
}

async function invoicesPanel(): Promise<HTMLElement> {
  const tab = await screen.findByRole("tab", { name: "Invoices" })
  expect(tab).toHaveAttribute("aria-selected", "true")
  return screen.getByRole("tabpanel", { name: "Invoices" })
}

interface StubbedServer {
  /** Bodies of every invoice query that carried a related edge. */
  related: Record<string, unknown>[]
  distincts: Record<string, unknown>[]
  patches: Record<string, unknown>[]
  customerReads: number
}

function stubServer(options: {
  writable: string[]
  /** Answer the first invoice page with a cursor to a second. */
  paged?: boolean
  /** The customer's invoices, when not the two drafts-and-posted. */
  invoices?: Record<string, unknown>[]
}): StubbedServer {
  const server: StubbedServer = {
    related: [],
    distincts: [],
    patches: [],
    customerReads: 0,
  }
  const customer = () => ({
    id: 4,
    code: "ADRIA",
    name: "Adria Consulting",
    _tide: {
      writable_fields: options.writable,
      protected_fields: [],
      actions: {},
    },
  })
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const body = init?.body
        ? (JSON.parse(String(init.body)) as Record<string, unknown>)
        : {}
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
        return jsonResponse(session(options.writable))
      }
      if (url.endsWith("/_tide/presentation")) {
        return jsonResponse(presentation)
      }
      if (url.endsWith("/customers/_query")) {
        return jsonResponse({ records: [customer()], next_cursor: null })
      }
      if (url.endsWith("/customers/4") && init?.method === "PATCH") {
        server.patches.push(body)
        return jsonResponse(
          { ...customer(), ...body },
          { headers: { ETag: '"2"' } },
        )
      }
      if (url.endsWith("/customers/4")) {
        server.customerReads += 1
        return jsonResponse(customer(), { headers: { ETag: '"1"' } })
      }
      if (url.endsWith("/invoices/_query")) {
        if (body.related) {
          server.related.push(body)
        }
        if (options.paged && body.cursor === "page-2") {
          return jsonResponse({
            records: [
              { id: 3, number: "INV-2026-0003", status: "posted", total: "5.00" },
            ],
            next_cursor: null,
          })
        }
        const statuses = (body.filters as { value: unknown }[] | undefined)
          ?.length
          ? ["draft"]
          : ["draft", "posted"]
        return jsonResponse({
          records: (
            options.invoices ?? [
              { id: 1, number: "INV-2026-0001", status: "draft", total: "100.00" },
              { id: 2, number: "INV-2026-0002", status: "posted", total: "40.00" },
            ]
          ).filter((row) => statuses.includes(String(row.status))),
          next_cursor: options.paged ? "page-2" : null,
        })
      }
      if (url.endsWith("/invoices/_distinct")) {
        server.distincts.push(body)
        return jsonResponse({
          values: [
            { value: "draft", display: "Draft" },
            { value: "posted", display: "Posted" },
          ],
          truncated: false,
        })
      }
      if (url.endsWith("/invoices/1")) {
        return jsonResponse({
          id: 1,
          number: "INV-2026-0001",
          status: "draft",
          total: "100.00",
          _tide: { writable_fields: [], protected_fields: [], actions: {} },
        })
      }
      throw new Error(`Unexpected URL ${url}`)
    }),
  )
  return server
}

function renderApp() {
  window.history.replaceState(null, "", "/?view=crm.Customer.browse")
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  })
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <App />
      </TooltipProvider>
    </QueryClientProvider>,
  )
}

function jsonResponse(value: unknown, init: ResponseInit = {}): Response {
  return new Response(JSON.stringify(value), {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...Object.fromEntries(new Headers(init.headers)),
    },
  })
}

function session(writable: string[]) {
  return {
    wire_version: "0.1",
    application: "TIDE Invoicing",
    application_version: "0.1.0",
    schema_version: "0.1",
    authentication: "development-bearer",
    principal: "development:api",
    roles: ["sales_clerk"],
    reports: [],
    entities: {
      "crm.Customer": {
        operations: ["list", "get", "create", "update"],
        draft_operations: [],
        readable_fields: ["id", "code", "name", "invoices"],
        writable_fields: writable,
        actions: [],
        audit: false,
      },
      "sales.Invoice": {
        operations: ["list", "get"],
        draft_operations: [],
        readable_fields: ["id", "number", "status", "total", "customer"],
        writable_fields: [],
        actions: [],
        audit: false,
      },
    },
  }
}

const column = {
  name: "code",
  label: "Code",
  field_type: "string",
  alignment: "left",
  format: null,
  format_options: null,
  target_entity: null,
  reference: null,
}

const formField = {
  ...column,
  writable: true,
  lookup: null,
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

const invoiceColumns = [
  { ...column, name: "number", label: "Number" },
  { ...column, name: "status", label: "Status", field_type: "choice" },
  {
    ...column,
    name: "total",
    label: "Total",
    field_type: "decimal",
    alignment: "right",
  },
]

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
          view: "crm.Customer.browse",
          entity: "crm.Customer",
          label: "Customers",
        },
        {
          view: "sales.Invoice.browse",
          entity: "sales.Invoice",
          label: "Invoices",
        },
      ],
    },
  ],
  views: {
    "crm.Customer.browse": {
      view: "crm.Customer.browse",
      entity: "crm.Customer",
      label: "Customers",
      resource_path: "/api/v1/customers",
      query_path: "/api/v1/customers/_query",
      identity_field: "id",
      columns: [
        column,
        { ...column, name: "name", label: "Name" },
      ],
      search_field: null,
      search_label: null,
      named_filters: [],
      sortable_fields: [],
      page_size: 25,
      operations: ["list", "get", "create", "update"],
      detail_view: "crm.Customer.edit",
    },
    "sales.Invoice.browse": {
      view: "sales.Invoice.browse",
      entity: "sales.Invoice",
      label: "Invoices",
      resource_path: "/api/v1/invoices",
      query_path: "/api/v1/invoices/_query",
      identity_field: "id",
      columns: [
        ...invoiceColumns,
        {
          ...column,
          name: "customer",
          label: "Customer",
          field_type: "reference",
        },
      ],
      search_field: null,
      search_label: null,
      named_filters: [],
      sortable_fields: ["number", "status", "total", "customer"],
      filterable_fields: ["status"],
      page_size: 25,
      operations: ["list", "get"],
      detail_view: "sales.Invoice.edit",
    },
  },
  forms: {
    "crm.Customer.edit": {
      view: "crm.Customer.edit",
      entity: "crm.Customer",
      label: "Customer",
      display_template: "code",
      fields: {
        code: { ...formField },
        name: { ...formField, name: "name", label: "Name" },
      },
      sections: [
        {
          kind: "group",
          label: "Customer",
          rows: [["code"], ["name"]],
          tab: null,
        },
        {
          kind: "collection",
          name: "invoices",
          label: "Invoices",
          record_label: "Invoice",
          entity: "sales.Invoice",
          view: "sales.Invoice.browse",
          identity_field: "id",
          sequence_field: null,
          columns: invoiceColumns,
          fields: {},
          groups: [],
          actions: [],
          draft_operations: [],
          writable: false,
          tab: null,
          source: "related",
          query_path: "/api/v1/invoices/_query",
          resource_path: "/api/v1/invoices",
          sortable_fields: ["number", "status", "total"],
          filterable_fields: ["status"],
          page_size: 10,
        },
      ],
      actions: [],
    },
    "sales.Invoice.edit": {
      view: "sales.Invoice.edit",
      entity: "sales.Invoice",
      label: "Invoice",
      display_template: "number",
      fields: {
        number: { ...formField, name: "number", label: "Number", writable: false },
        status: {
          ...formField,
          name: "status",
          label: "Status",
          field_type: "choice",
          writable: false,
        },
      },
      sections: [
        {
          kind: "group",
          label: "Invoice",
          rows: [["number", "status"]],
          tab: null,
        },
      ],
      actions: [],
    },
  },
}
