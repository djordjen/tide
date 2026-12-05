/**
 * `time` and `duration` values, as the wire carries them and as a person
 * reads and types them.
 *
 * The server's codec is `tide.temporal`; this is its browser half. A time
 * travels as `HH:MM:SS` and a duration as ISO 8601 (`PT1H30M`), and both
 * are shown and typed in the short clock form -- `09:00`, `1:30` -- with
 * seconds appearing only when they say something.
 */

const CLOCK = /^(-?)(\d+):([0-5]\d)(?::([0-5]\d)(?:\.\d+)?)?$/
const ISO_DURATION =
  /^(-?)P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$/

/** Total seconds of a wire time or a typed `H:MM[:SS]`, or null. */
function clockSeconds(text: string): number | null {
  const match = CLOCK.exec(text.trim())
  if (!match) {
    return null
  }
  const seconds =
    Number(match[2]) * 3600 + Number(match[3]) * 60 + Number(match[4] ?? 0)
  return match[1] ? -seconds : seconds
}

/** Total seconds of an ISO 8601 or clock-form duration, or null. */
export function durationSeconds(value: unknown): number | null {
  if (typeof value === "number") {
    return Number.isFinite(value) ? value : null
  }
  if (typeof value !== "string") {
    return null
  }
  const iso = ISO_DURATION.exec(value.trim())
  if (iso && value.trim() !== "P" && value.trim() !== "-P") {
    const seconds =
      Number(iso[2] ?? 0) * 86400 +
      Number(iso[3] ?? 0) * 3600 +
      Number(iso[4] ?? 0) * 60 +
      Number(iso[5] ?? 0)
    return iso[1] ? -seconds : seconds
  }
  return clockSeconds(value)
}

function clockText(total: number, padHours: boolean): string {
  const rounded = Math.round(Math.abs(total))
  const hours = Math.floor(rounded / 3600)
  const minutes = Math.floor((rounded % 3600) / 60)
  const seconds = rounded % 60
  const head = `${total < 0 ? "-" : ""}${
    padHours ? String(hours).padStart(2, "0") : hours
  }:${String(minutes).padStart(2, "0")}`
  return seconds ? `${head}:${String(seconds).padStart(2, "0")}` : head
}

/** `09:00`, or `09:00:05` when the seconds say something. */
export function displayTime(value: unknown): string {
  const seconds = typeof value === "string" ? clockSeconds(value) : null
  return seconds === null || seconds < 0
    ? String(value ?? "")
    : clockText(seconds, true)
}

/** `1:30`, `26:00:05`, `-0:15` -- hours unbounded, never days. */
export function displayDuration(value: unknown): string {
  const seconds = durationSeconds(value)
  return seconds === null ? String(value ?? "") : clockText(seconds, false)
}

/** Whether a typed value reads as a wall-clock time. */
export function isTimeText(text: string): boolean {
  const seconds = clockSeconds(text)
  return seconds !== null && seconds >= 0 && seconds < 86400
}

/** Whether a typed value reads as a length of time. */
export function isDurationText(text: string): boolean {
  return durationSeconds(text) !== null
}
