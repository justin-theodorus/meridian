import { expect, test, vi } from 'vitest'
import {
  formatAmount,
  formatChange,
  formatDifference,
  formatExactAmount,
  formatFeeRate,
  formatMoney,
  formatPercent,
  formatPnl,
  formatRate,
} from '@/lib/format'

test.each([
  ['1234567890.12345678', '1,234,567,890.12345678'],
  ['0.00000001', '0.00000001'],
  ['-0.1', '-0.1'],
])('amount %s keeps every digit', (value, text) => {
  expect(formatAmount(value)).toBe(text)
})

test.each([
  ['1234.565', '1,234.57'],
  ['-0.05', '-0.05'],
  ['-0.001', '0.00'],
])('P&L %s is shown to two decimals', (value, text) => {
  expect(formatPnl(value)).toBe(text)
})

test('money keeps two decimals', () => {
  expect(formatMoney('12991117344.5')).toBe('12,991,117,344.50')
})

test.each([
  ['0.0000704933519985', '0.0000704934'],
  ['1.29911173446', '1.29911'],
  ['1', '1'],
])('rate %s is shown to six significant digits', (value, text) => {
  expect(formatRate(value)).toBe(text)
})

test('a fee rate keeps every digit', () => {
  expect(formatFeeRate('0.00015')).toBe('0.015%')
  expect(formatFeeRate('0.00000001')).toBe('0.000001%')
})

test('a share is a percentage, or a dash without one', () => {
  expect(formatPercent(0.12345)).toBe('12.35%')
  expect(formatPercent(null)).toBe('-')
})

test('a calendar date is the same day in every time zone', async () => {
  vi.stubEnv('TZ', 'America/New_York')
  vi.resetModules()
  const { formatCalendarDate } = await import('@/lib/format')

  expect(formatCalendarDate('2026-12-24')).toBe('24 Dec 2026')

  vi.unstubAllEnvs()
})

test('an exact amount keeps digits beyond the eighth decimal', () => {
  expect(formatExactAmount('1234.000000000000000001')).toBe('1,234.000000000000000001')
})

test.each([
  ['0.5', '+0.5'],
  ['-30000', '-30,000'],
])('change %s has its sign', (value, text) => {
  expect(formatChange(value)).toBe(text)
})

test.each([
  ['1.40000001', '1.4', '+0.00000001'],
  ['0', '3', '-3'],
  ['-2', '-0.5', '-1.5'],
  ['-0.5', '0.25', '-0.75'],
  [
    '123456789012345678901234567890.1',
    '0.000000000000000001',
    '+123,456,789,012,345,678,901,234,567,890.099999999999999999',
  ],
])('%s differs from %s by %s', (value, from, text) => {
  expect(formatDifference(value, from)).toBe(text)
})
