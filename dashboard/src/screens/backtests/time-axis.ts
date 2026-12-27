const SECOND = 1_000
const MINUTE = 60 * SECOND
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR
const MAX_TICKS = 6
const STEPS = [
  ...[1, 2, 5, 10, 15, 30].map((n) => n * SECOND),
  ...[1, 2, 5, 10, 15, 30].map((n) => n * MINUTE),
  ...[1, 2, 3, 6, 12].map((n) => n * HOUR),
  ...[1, 2, 7, 14, 30].map((n) => n * DAY),
]

const second = new Intl.DateTimeFormat('en-GB', { timeStyle: 'medium' })
const minute = new Intl.DateTimeFormat('en-GB', { timeStyle: 'short' })
const minuteOfDay = new Intl.DateTimeFormat('en-GB', {
  day: 'numeric',
  month: 'short',
  hour: '2-digit',
  minute: '2-digit',
})
const day = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short' })

export interface TimeAxis {
  ticks: number[]
  format: (time: number) => string
}

/** Round times between two others in milliseconds, for the ticks of a chart. */
export function timeAxis(start: number, end: number): TimeAxis {
  const span = end - start
  const step =
    STEPS.find((each) => span / each < MAX_TICKS) ?? Math.ceil(span / MAX_TICKS / DAY) * DAY
  // Round in local time, which is what the labels show.
  const offset = new Date(start).getTimezoneOffset() * MINUTE
  const first = Math.ceil((start - offset) / step) * step + offset
  const count = Math.max(0, Math.floor((end - first) / step) + 1)
  return {
    ticks: Array.from({ length: count }, (_, index) => first + index * step),
    format: (time) => formatFor(step, span).format(time),
  }
}

function formatFor(step: number, span: number): Intl.DateTimeFormat {
  if (step >= DAY) {
    return day
  }
  if (span > DAY) {
    return minuteOfDay
  }
  return step < MINUTE ? second : minute
}
