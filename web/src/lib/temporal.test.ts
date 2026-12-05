import { describe, expect, it } from "vitest"

import {
  displayDuration,
  displayTime,
  durationSeconds,
  isDurationText,
  isTimeText,
} from "@/lib/temporal"

describe("time values", () => {
  it("shows the wire form without seconds it does not have", () => {
    expect(displayTime("09:00:00")).toBe("09:00")
    expect(displayTime("09:00:05")).toBe("09:00:05")
    expect(displayTime("13:30")).toBe("13:30")
  })

  it("leaves what it cannot read exactly as it came", () => {
    expect(displayTime("soon")).toBe("soon")
    expect(displayTime(null)).toBe("")
  })

  it("recognises a typed wall-clock time and nothing past a day", () => {
    expect(isTimeText("9:30")).toBe(true)
    expect(isTimeText("23:59:59")).toBe(true)
    expect(isTimeText("24:00")).toBe(false)
    expect(isTimeText("-1:00")).toBe(false)
    expect(isTimeText("noon")).toBe(false)
  })
})

describe("duration values", () => {
  it("reads every ISO shape the server emits", () => {
    expect(durationSeconds("PT1H30M")).toBe(5400)
    expect(durationSeconds("PT0S")).toBe(0)
    expect(durationSeconds("-PT15M")).toBe(-900)
    expect(durationSeconds("P2DT5S")).toBe(172805)
    expect(durationSeconds("PT1.5S")).toBe(1.5)
    expect(durationSeconds("P")).toBeNull()
    expect(durationSeconds("a while")).toBeNull()
  })

  it("shows hours and minutes, with seconds only when they matter", () => {
    expect(displayDuration("PT1H30M")).toBe("1:30")
    expect(displayDuration("P1DT2H5S")).toBe("26:00:05")
    expect(displayDuration("-PT15M")).toBe("-0:15")
    expect(displayDuration("PT0S")).toBe("0:00")
  })

  it("reads what a person types the same way", () => {
    expect(durationSeconds("1:30")).toBe(5400)
    expect(displayDuration("1:30")).toBe("1:30")
    expect(isDurationText("0:45")).toBe(true)
    expect(isDurationText("forty-five")).toBe(false)
  })
})
