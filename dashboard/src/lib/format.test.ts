import { expect, test } from 'vitest'
import { formatAmount, formatPnl } from '@/lib/format'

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
