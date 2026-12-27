import { formatPnl } from '@/lib/format'
import { cn } from '@/lib/utils'

/** P&L in the Quote asset. */
export function Pnl({ value }: { value: string }) {
  const text = formatPnl(value)
  const isZero = !/[1-9]/.test(text)
  const isLoss = text.startsWith('-')
  return (
    <span
      className={cn(
        'tabular-nums',
        !isZero && (isLoss ? 'text-destructive' : 'text-emerald-700 dark:text-emerald-400'),
      )}
    >
      {text}
    </span>
  )
}
