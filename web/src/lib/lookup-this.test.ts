import { describe, expect, it } from "vitest"

import type {
  TideFormPresentation,
  TidePresentationFormField,
  TidePresentationLookup,
} from "@/lib/contracts"
import { lookupThisValues } from "@/lib/lookup-this"

// What a picker hands over of the record its filter reads (`$this`): the
// value of each path's first field as the form holds it, typed for the
// wire -- or, on a line whose path runs through its owner, the owner's
// next field as the owner's form holds it. The server walks the rest.

function field(
  name: string,
  field_type: TidePresentationFormField["field_type"],
): TidePresentationFormField {
  return {
    name,
    label: name,
    field_type,
    alignment: "left",
    format: null,
    format_options: null,
    target_entity: field_type === "reference" ? "tp.Target" : null,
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
    has_default: false,
    default_value: null,
  }
}

function form(...fields: TidePresentationFormField[]): TideFormPresentation {
  return {
    view: "tp.Thing.edit",
    entity: "tp.Thing",
    title: "Thing",
    identity_field: "id",
    version_field: null,
    fields: Object.fromEntries(fields.map((item) => [item.name, item])),
    sections: [],
  } as unknown as TideFormPresentation
}

function lookup(paths: string[] | null): TidePresentationLookup {
  return {
    view: "tp.Target.lookup",
    title: "Target",
    owner_entity: "tp.Thing",
    field: "target",
    target_entity: "tp.Target",
    resource_path: "/api/v1/targets",
    query_path: "/api/v1/targets/_query",
    selection_path: "/api/v1/things/_select",
    identity_field: "id",
    columns: [],
    search_fields: ["name"],
    page_size: 20,
    operations: ["list", "get"],
    create_view: null,
    source: { entity: "tp.Thing", field: "target" },
    this: paths,
  }
}

const invoice = form(field("customer", "reference"), field("level", "integer"))

describe("the values a dependent picker hands over", () => {
  it("hands over nothing for a filter that reads nothing of the record", () => {
    expect(lookupThisValues(lookup(null), invoice, {}, {})).toBeUndefined()
    expect(lookupThisValues(lookup([]), invoice, {}, {})).toBeUndefined()
  })

  it("reads the draft, typed as a save would send it", () => {
    expect(
      lookupThisValues(
        lookup(["customer", "level"]),
        invoice,
        { customer: 2, level: "3" },
        {},
      ),
    ).toEqual({ customer: 2, level: 3 })
    // An empty control is null, the value a save would store.
    expect(
      lookupThisValues(lookup(["customer"]), invoice, { customer: "" }, {}),
    ).toEqual({ customer: null })
  })

  it("hands over the first field of a path and leaves the walk", () => {
    expect(
      lookupThisValues(
        lookup(["customer.region", "customer.region.zone"]),
        invoice,
        { customer: 7 },
        {},
      ),
    ).toEqual({ customer: 7 })
  })

  it("reads a field the form does not show off the record as read", () => {
    const shown = form(field("level", "integer"))
    expect(
      lookupThisValues(lookup(["customer"]), shown, { level: "1" }, {
        record: { form: shown, draft: { level: "1" }, stored: { customer: 5 } },
      }),
    ).toEqual({ customer: 5 })
    // A new record has nothing stored to read.
    expect(
      lookupThisValues(lookup(["customer"]), shown, { level: "1" }, {}),
    ).toEqual({ customer: null })
  })

  it("reads a line's owner as its form holds it, unsaved", () => {
    const seat = form(field("name", "string"), field("hotel", "reference"))
    const course = form(field("course_type", "reference"))
    expect(
      lookupThisValues(
        lookup(["course.course_type", "course.course_type.family"]),
        seat,
        { id: 4, course: 1, name: "Window" },
        { owner: { field: "course", form: course, draft: { course_type: 2 } } },
      ),
    ).toEqual({ "course.course_type": 2 })
  })

  it("reads a line's own fields off the line, owner or not", () => {
    const seat = form(field("name", "string"), field("hotel", "reference"))
    const course = form(field("course_type", "reference"))
    // The row holds what it read, so a field its editor does not show is
    // still there to hand over.
    expect(
      lookupThisValues(
        lookup(["deck"]),
        seat,
        { id: 4, course: 1, deck: 3, name: "Window" },
        { owner: { field: "course", form: course, draft: { course_type: 2 } } },
      ),
    ).toEqual({ deck: 3 })
    // A server that does not name the owner field: the line's own
    // reference is handed over and the server walks the stored owner.
    expect(
      lookupThisValues(
        lookup(["course.course_type"]),
        seat,
        { id: 4, course: 1, name: "Window" },
        {},
      ),
    ).toEqual({ course: 1 })
  })
})
