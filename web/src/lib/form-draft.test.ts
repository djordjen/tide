import { describe, expect, it } from "vitest"

import type {
  TideFormPresentation,
  TidePresentationFormCollection,
  TidePresentationFormField,
} from "@/lib/contracts"
import {
  acceptsNumericDraft,
  changedMutationPayload,
  collectionDraftRows,
  collectionEditorForm,
  formDraft,
  isEditableForm,
  mutationPayload,
  newCollectionDraft,
  normalizeNumericDraft,
  changeRuleDraft,
  draftValues,
  shiftIsoDate,
  validateFormDraft,
  seededFormDraft,
} from "@/lib/form-draft"

describe("metadata-driven form drafts", () => {
  it("applies defaults and preserves exact decimal payload text", () => {
    // The manifest carries no defaults; the server's answer for a new
    // record does, and is what a draft is made from.
    expect(formDraft(productForm)).toEqual({
      code: "",
      unit_price: "",
      name: "",
      active: false,
    })
    const draft = formDraft(productForm, { active: true })
    expect(draft).toEqual({
      code: "",
      unit_price: "",
      name: "",
      active: true,
    })

    const values = {
      ...draft,
      code: "SUP-NEW",
      unit_price: "1234.5",
      name: "Priority support",
    }
    expect(
      mutationPayload(
        productForm,
        values,
        new Set(["code", "unit_price", "name", "active"]),
      ),
    ).toEqual({
      code: "SUP-NEW",
      unit_price: "1234.5",
      name: "Priority support",
      active: true,
    })
  })

  it("opens a new record with what the server says it starts with", () => {
    expect(formDraft(productForm, { active: true })).toEqual({
      code: "",
      unit_price: "",
      name: "",
      active: true,
    })
  })

  it("seeds a duplicate draft without drowning defaults", () => {
    // A duplicate carries only what the original could offer; a field the
    // seed does not mention keeps its default -- what the server said a new
    // record starts with -- rather than being overwritten with nothing.
    const seeded = seededFormDraft(
      productForm,
      { code: "SUP", unit_price: "240.00" },
      { active: true },
    )
    expect(seeded).toEqual({
      code: "SUP",
      unit_price: "240.00",
      name: "",
      active: true, // the default survives: the seed says nothing about it
    })
  })

  it("validates masks, required fields, and decimal constraints", () => {
    const errors = validateFormDraft(
      productForm,
      {
        code: "lowercase",
        unit_price: "-1.000",
        name: "",
        active: true,
      },
      new Set(["code", "unit_price", "name", "active"]),
    )

    expect(errors).toEqual({
      code: "Code has an invalid format.",
      unit_price: "Unit Price has an invalid numeric format.",
      name: "Name is required.",
    })
  })

  it("enforces numeric typing and emits update changes only", () => {
    const price = productForm.fields.unit_price
    expect(acceptsNumericDraft(price, "10.2")).toBe(true)
    expect(acceptsNumericDraft(price, "10.234")).toBe(false)
    expect(normalizeNumericDraft(price, "10,2")).toBe("10.20")
    expect(shiftIsoDate("2026-07-11", 1)).toBe("2026-07-12")
    expect(shiftIsoDate("2026-07-11", -1)).toBe("2026-07-10")

    expect(
      changedMutationPayload(
        productForm,
        {
          code: "SUP",
          unit_price: "10.00",
          name: "Updated support",
          active: true,
        },
        new Set(["code", "unit_price", "name", "active"]),
        {
          id: 1,
          code: "SUP",
          unit_price: "10.00",
          name: "Support",
          active: true,
        },
      ),
    ).toEqual({ name: "Updated support" })
  })

  it("asks the change rules in the server's wire types, not the input's", () => {
    // Every editor hands back a string. The server's decoder takes an
    // integer only as a JSON number, so a draft passed through unconverted
    // is refused whole and the rules answer nothing.
    const payload = changeRuleDraft(invoiceLineForm, {
      line_number: "1",
      quantity: "3",
      description: "",
      product: null,
      taxable: false,
    })

    expect(payload).toEqual({
      line_number: 1,
      quantity: "3",
      description: null,
      product: null,
      taxable: false,
    })
    expect(typeof payload.line_number).toBe("number")
    expect(typeof payload.quantity).toBe("string")
  })

  it("tells the change rules a cleared field is empty", () => {
    // Clearing a product is a change a rule reads: the server lays these
    // values over the stored record, so a field left out would be read as
    // the stored product instead.
    expect(
      changeRuleDraft(invoiceLineForm, { ...formDraft(invoiceLineForm), product: "" }),
    ).toMatchObject({ product: null })
    // A field the draft never held is not one somebody cleared.
    expect(changeRuleDraft(invoiceLineForm, {})).toEqual({})
  })

  it("takes the rules' answer back as the form holds values", () => {
    expect(
      draftValues(invoiceLineForm, {
        description: null,
        quantity: "2.000",
        taxable: true,
        not_on_the_form: "x",
      }),
    ).toEqual({ description: "", quantity: "2.000", taxable: true })
  })
})

describe("editable form types", () => {
  it("does not lock a whole record out of editing over a uuid key", () => {
    // isEditableForm is all-or-nothing: one unrecognised type takes the edit
    // action away from every field on the record, not just its own.
    const guidForm: TideFormPresentation = {
      ...productForm,
      fields: {
        id: field({ name: "id", label: "Id", field_type: "uuid" }),
        name: field({ name: "name", label: "Name" }),
      },
    }

    expect(isEditableForm(guidForm)).toBe(true)
  })
})

const productForm: TideFormPresentation = {
  view: "catalog.Product.edit",
  entity: "catalog.Product",
  label: "Product",
  display_template: "{code} - {name}",
  fields: {
    code: field({
      name: "code",
      label: "Code",
      required: true,
      max_length: 30,
      regex: "[A-Z][A-Z0-9-]{0,29}",
    }),
    unit_price: field({
      name: "unit_price",
      label: "Unit Price",
      field_type: "decimal",
      required: true,
      numeric_mask: "0.00",
      precision: 12,
      scale: 2,
      minimum: "0",
    }),
    name: field({
      name: "name",
      label: "Name",
      required: true,
      max_length: 120,
    }),
    active: field({
      name: "active",
      label: "Active",
      field_type: "boolean",
    }),
  },
  sections: [
    {
      kind: "group",
      label: "Product",
      rows: [
        ["code", "unit_price"],
        ["name", "active"],
      ],
      tab: null,
    },
  ],
}

describe("collections the renderer knows nothing about", () => {
  it("numbers a new row through the field the manifest orders by", () => {
    const draft = newCollectionDraft(
      shipmentStops,
      [{ position: "1" }, { position: "2" }],
      {},
    )

    expect(draft.position).toBe("3")
  })

  it("leaves numbering alone when the manifest names no ordering field", () => {
    const draft = newCollectionDraft(
      { ...shipmentStops, sequence_field: null },
      [{ position: "1" }],
      {},
    )

    expect(draft.position).toBe("")
  })

  it("labels one row with the label the manifest sends", () => {
    const form = collectionEditorForm(shipmentStops)

    expect(form?.label).toBe("Entry")
  })

  it("keeps a record label no English pluralisation rule would produce", () => {
    const form = collectionEditorForm({
      ...shipmentStops,
      label: "Positionen",
      record_label: "Position",
    })

    expect(form?.label).toBe("Position")
  })
})

const invoiceLineForm: TideFormPresentation = {
  view: "sales.InvoiceLine.edit",
  entity: "sales.InvoiceLine",
  label: "Invoice Line",
  display_template: null,
  fields: {
    line_number: field({
      name: "line_number",
      label: "Line Number",
      field_type: "integer",
      required: true,
      numeric_mask: "0",
    }),
    quantity: field({
      name: "quantity",
      label: "Quantity",
      field_type: "decimal",
      required: true,
      numeric_mask: "0.000",
      precision: 12,
      scale: 3,
    }),
    description: field({
      name: "description",
      label: "Description",
      required: true,
      max_length: 200,
    }),
    product: field({
      name: "product",
      label: "Product",
      field_type: "reference",
      required: true,
      target_entity: "catalog.Product",
    }),
    taxable: field({
      name: "taxable",
      label: "Taxable",
      field_type: "boolean",
    }),
  },
  sections: [
    {
      kind: "group",
      label: "Line",
      rows: [
        ["line_number", "quantity"],
        ["description", "product"],
        ["taxable"],
      ],
      tab: null,
    },
  ],
}

const shipmentStops: TidePresentationFormCollection = {
  kind: "collection",
  name: "stops",
  label: "Entries",
  record_label: "Entry",
  entity: "logistics.ShipmentStop",
  view: "logistics.ShipmentStop.inline",
  identity_field: "id",
  sequence_field: "position",
  columns: [],
  fields: {
    position: field({
      name: "position",
      label: "Position",
      field_type: "integer",
    }),
  },
  groups: [
    { kind: "group", label: "Stop", rows: [["position"]], tab: null },
  ],
  tab: null,
}

function field(
  overrides: Partial<TidePresentationFormField> & {
    name: string
    label: string
  },
): TidePresentationFormField {
  const { name, label, ...fieldOverrides } = overrides
  return {
    name,
    label,
    field_type: "string",
    alignment: "left",
    format: null,
    format_options: null,
    target_entity: null,
    reference: null,
    values: [],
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
    ...fieldOverrides,
  }
}

describe("a collection draft row", () => {
  it("leaves the server's resolved reference names behind", () => {
    const rows = collectionDraftRows(lineCollection, [
      {
        id: 1,
        product: 4,
        description: "Consulting",
        _tide: {
          protected_fields: ["description"],
          references: { product: "CONS - Consulting hour" },
        },
      },
    ])

    // The row is about to be edited. `protected_fields` is a fact about the
    // field and survives; a resolved name belongs to the value it named, and
    // the point of a draft is that the value can change.
    expect(rows[0]._tide).toEqual({ protected_fields: ["description"] })
  })

  it("keeps an envelope that has nothing value-shaped in it", () => {
    const rows = collectionDraftRows(lineCollection, [
      { id: 1, product: 4, description: "Consulting", _tide: { protected_fields: ["description"] } },
    ])

    expect(rows[0]._tide).toEqual({ protected_fields: ["description"] })
  })
})

const productField: TidePresentationFormField = {
  name: "product",
  label: "Product",
  field_type: "reference",
  alignment: "left",
  format: null,
  format_options: null,
  target_entity: "catalog.Product",
  reference: null,
  values: [],
  writable: true,
  required: true,
  help: null,
  max_length: null,
  choices: [],
  regex: null,
  numeric_mask: null,
  precision: null,
  scale: null,
  minimum: null,
  maximum: null,
}

const descriptionField: TidePresentationFormField = {
  name: "description",
  label: "Description",
  field_type: "string",
  alignment: "left",
  format: null,
  format_options: null,
  target_entity: null,
  reference: null,
  values: [],
  writable: true,
  required: true,
  help: null,
  max_length: 200,
  choices: [],
  regex: null,
  numeric_mask: null,
  precision: null,
  scale: null,
  minimum: null,
  maximum: null,
}

const lineCollection: TidePresentationFormCollection = {
  kind: "collection",
  name: "lines",
  label: "Lines",
  record_label: "Line",
  entity: "sales.InvoiceLine",
  view: "sales.InvoiceLine.inline",
  identity_field: "id",
  sequence_field: null,
  columns: [],
  fields: { product: productField, description: descriptionField },
  groups: [
    { kind: "group", label: "Line", rows: [["product", "description"]], tab: null },
  ],
  actions: [],
  draft_operations: ["create", "update"],
  writable: true,
  tab: null,
}

describe("time and duration fields", () => {
  const periodForm = {
    view: "demo.Period.edit",
    entity: "demo.Period",
    label: "Period",
    display_template: null,
    fields: {
      starts: field({ name: "starts", label: "Starts", field_type: "time" }),
      remind_in: field({
        name: "remind_in",
        label: "Remind In",
        field_type: "duration",
      }),
    },
    sections: [],
  } as unknown as TideFormPresentation
  const writable = new Set(["starts", "remind_in"])
  const stored = { starts: "09:00:00", remind_in: "PT1H30M" }

  it("keeps a form holding them editable", () => {
    expect(isEditableForm(periodForm)).toBe(true)
  })

  it("drafts the clock forms a person reads and types", () => {
    expect(formDraft(periodForm, stored)).toEqual({
      starts: "09:00",
      remind_in: "1:30",
    })
  })

  it("sends nothing for a field nobody touched", () => {
    // `09:00` typed and `09:00:00` stored are one value, as are `1:30`
    // and `PT1H30M`: compared as written they would ride every save.
    const draft = formDraft(periodForm, stored)
    expect(
      changedMutationPayload(periodForm, draft, writable, stored),
    ).toEqual({})

    expect(
      changedMutationPayload(
        periodForm,
        { ...draft, remind_in: "0:45" },
        writable,
        stored,
      ),
    ).toEqual({ remind_in: "0:45" })
  })

  it("names the field when the text is not a time or a duration", () => {
    expect(
      validateFormDraft(
        periodForm,
        { starts: "noon", remind_in: "a while" },
        writable,
      ),
    ).toEqual({
      starts: "Starts must be a time, such as 09:30.",
      remind_in: "Remind In must be hours and minutes, such as 1:30.",
    })
    expect(
      validateFormDraft(
        periodForm,
        { starts: "13:30", remind_in: "2:00" },
        writable,
      ),
    ).toEqual({})
  })
})
