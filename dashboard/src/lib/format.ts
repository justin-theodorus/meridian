// The gateway sends amounts as decimal strings. `format` takes them as they are, without rounding
// them to a binary number first.
type DecimalString = Intl.StringNumericLiteral

const amount = new Intl.NumberFormat('en-US', { maximumFractionDigits: 8 })
// More than the 26 decimals the Ledger can hold.
const exact = new Intl.NumberFormat('en-US', { maximumFractionDigits: 40 })
const change = new Intl.NumberFormat('en-US', {
  maximumFractionDigits: 40,
  signDisplay: 'exceptZero',
})
const money = new Intl.NumberFormat('en-US', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
  signDisplay: 'negative',
})
const rate = new Intl.NumberFormat('en-US', { maximumSignificantDigits: 6 })
const percent = new Intl.NumberFormat('en-US', { style: 'percent', maximumFractionDigits: 2 })
const feeRate = new Intl.NumberFormat('en-US', { style: 'percent', maximumFractionDigits: 6 })
const tick = new Intl.NumberFormat('en-US', { notation: 'compact', maximumSignificantDigits: 4 })
const moment = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'medium' })
const day = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium' })
const calendarDate = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeZone: 'UTC' })

/** Every digit of an amount, with separators. */
export function formatAmount(value: string): string {
  return amount.format(value as DecimalString)
}

/** An amount with all its decimals, also those too small to trade, so that unequal ones look unequal. */
export function formatExactAmount(value: string): string {
  return exact.format(value as DecimalString)
}

/** What was added or, below zero, taken away, with all its decimals. */
export function formatChange(value: string): string {
  return change.format(value as DecimalString)
}

/** How much more `value` is than `from`, with all its decimals. */
export function formatDifference(value: string, from: string): string {
  const scale = Math.max(decimals(value), decimals(from))
  return formatChange(`${inUnits(value, scale) - inUnits(from, scale)}e-${scale}`)
}

const decimals = (value: string) => value.split('.')[1]?.length ?? 0

/** The amount as a whole number of its unit at `scale` decimals. */
function inUnits(value: string, scale: number): bigint {
  const [whole = '', fraction = ''] = value.split('.')
  return BigInt(whole + fraction.padEnd(scale, '0'))
}

/** P&L in the Quote asset, to two decimals. */
export function formatPnl(value: string): string {
  return formatMoney(value)
}

/** An amount of a fiat currency, to two decimals. */
export function formatMoney(value: string): string {
  return money.format(value as DecimalString)
}

/** An exchange rate, to six significant digits, as the ECB gives them. */
export function formatRate(value: string): string {
  return rate.format(value as DecimalString)
}

/** A share such as 0.5 as a percentage, or a dash if there is none. */
export function formatPercent(value: number | null): string {
  return value === null ? '-' : percent.format(value)
}

/** Every digit of a fee rate such as 0.00015, as a percentage. */
export function formatFeeRate(value: string): string {
  return feeRate.format(value as DecimalString)
}

export function formatCount(value: number): string {
  return amount.format(value)
}

/** A short number for the axis of a chart. */
export function formatTick(value: number): string {
  return tick.format(value)
}

export function formatMoment(value: string): string {
  return moment.format(new Date(value))
}

export function formatDay(value: string): string {
  return day.format(new Date(value))
}

/** A calendar date without a time, such as 2026-12-24. */
export function formatCalendarDate(value: string): string {
  return calendarDate.format(new Date(value))
}
