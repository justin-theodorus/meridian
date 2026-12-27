// The gateway sends amounts as decimal strings. `format` takes them as they are, without rounding
// them to a binary number first.
type DecimalString = Intl.StringNumericLiteral

const amount = new Intl.NumberFormat('en-US', { maximumFractionDigits: 8 })
const pnl = new Intl.NumberFormat('en-US', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
  signDisplay: 'negative',
})
const moment = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'medium' })
const day = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium' })

/** Every digit of an amount, with separators. */
export function formatAmount(value: string): string {
  return amount.format(value as DecimalString)
}

/** P&L in the Quote asset, to two decimals. */
export function formatPnl(value: string): string {
  return pnl.format(value as DecimalString)
}

export function formatMoment(value: string): string {
  return moment.format(new Date(value))
}

export function formatDay(value: string): string {
  return day.format(new Date(value))
}
