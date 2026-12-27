/** A strategy's parameters on one line. */
export function formatParams(params: Readonly<Record<string, unknown>>): string {
  const parts = Object.entries(params).map(([name, value]) => `${name}=${JSON.stringify(value)}`)
  return parts.length > 0 ? parts.join(', ') : '-'
}
