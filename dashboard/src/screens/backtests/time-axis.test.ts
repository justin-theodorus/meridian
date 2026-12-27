import { afterEach, expect, test, vi } from 'vitest'
import { timeAxis } from '@/screens/backtests/time-axis'

const MINUTE = 60_000
const DAY = 24 * 60 * MINUTE
const START = Date.UTC(2024, 0, 1, 0, 7)

afterEach(() => {
  vi.unstubAllEnvs()
})

test.each([
  ['seconds', 3_000, 1_000],
  ['an hour', 60 * MINUTE, 15 * MINUTE],
  ['a day', DAY, 6 * 60 * MINUTE],
  ['a month', 31 * DAY, 7 * DAY],
  ['years', 1_000 * DAY, 167 * DAY],
])('a range of %s gets a few round times', (_, span, step) => {
  vi.stubEnv('TZ', 'UTC')
  const { ticks } = timeAxis(START, START + span)

  expect(ticks.length).toBeGreaterThan(1)
  expect(ticks.length).toBeLessThanOrEqual(6)
  expect(ticks.every((tick) => tick % step === 0)).toBe(true)
  expect(ticks[0]).toBeGreaterThanOrEqual(START)
  expect(ticks.at(-1)).toBeLessThanOrEqual(START + span)
})

test('the labels have what tells the times of the range apart', () => {
  const label = (span: number) => timeAxis(START, START + span).format(START)

  expect(label(3_000)).toMatch(/^\d\d:\d\d:\d\d$/)
  expect(label(60 * MINUTE)).toMatch(/^\d\d:\d\d$/)
  expect(label(2 * DAY)).toMatch(/^\d+ \w+.*\d\d:\d\d$/)
  expect(label(31 * DAY)).toMatch(/^\d+ \w+$/)
})

test('days start at midnight where the page is read', () => {
  vi.stubEnv('TZ', 'America/New_York')

  const { ticks } = timeAxis(START, START + 5 * DAY)

  expect(ticks.map((tick) => new Date(tick).getHours())).toEqual([0, 0, 0, 0, 0])
})

test('a range without length is no problem', () => {
  expect(timeAxis(START, START).ticks.length).toBeLessThanOrEqual(1)
})
