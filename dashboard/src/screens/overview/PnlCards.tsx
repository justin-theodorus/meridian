import type { PositionsMessage } from '@/api/account-stream'
import { Pnl } from '@/components/Pnl'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'

const FIGURES = [
  {
    key: 'daily_pnl',
    title: 'P&L today',
    description: 'USDT since 00:00 Singapore time, without fees',
  },
  {
    key: 'realized_pnl_today',
    title: 'Realized today',
    description: 'USDT against Average cost, without fees',
  },
  {
    key: 'unrealized_pnl',
    title: 'Unrealized',
    description: 'USDT against Average cost, at Mid',
  },
] as const

/** Null while it is loading. */
export function PnlCards({ pnl }: { pnl: PositionsMessage | null }) {
  return (
    <div className="grid gap-4 md:grid-cols-3">
      {FIGURES.map(({ key, title, description }) => (
        <Card key={key} role="group" aria-label={title}>
          <CardHeader>
            <CardTitle>{title}</CardTitle>
            <CardDescription>{description}</CardDescription>
          </CardHeader>
          <CardContent className="text-2xl font-semibold">
            {pnl ? <Pnl value={pnl[key]} /> : <Skeleton className="h-8 w-32" />}
          </CardContent>
        </Card>
      ))}
    </div>
  )
}
