import { useState } from 'react'
import type { Trade } from '@/api/backtests'
import { type Column, DataTable } from '@/components/DataTable'
import { SideBadge } from '@/components/SideBadge'
import { Button } from '@/components/ui/button'
import { formatAmount, formatCount, formatMoment } from '@/lib/format'

const ROWS_AT_ONCE = 100

const COLUMNS: readonly Column<Trade>[] = [
  { title: 'Time', cell: (row) => formatMoment(row.timestamp) },
  { title: 'Symbol', cell: (row) => row.symbol },
  { title: 'Side', cell: (row) => <SideBadge side={row.side} /> },
  { title: 'Price', cell: (row) => formatAmount(row.price), isNumeric: true },
  { title: 'Quantity', cell: (row) => formatAmount(row.quantity), isNumeric: true },
  { title: 'Fee', cell: (row) => formatAmount(row.fee), isNumeric: true },
]

interface TradesTableProps {
  /** The first trades of the run. The gateway does not keep all of a long one. */
  trades: readonly Trade[]
  fillCount: number
}

export function TradesTable({ trades, fillCount }: TradesTableProps) {
  const [shown, setShown] = useState(ROWS_AT_ONCE)
  return (
    <div className="flex flex-col gap-4">
      <DataTable
        title="Trades"
        columns={COLUMNS}
        rows={trades.slice(0, shown)}
        rowKey={(row) => row.fill_id}
        emptyText="No trades"
      />
      {shown < trades.length && (
        <Button
          variant="outline"
          className="self-center"
          onClick={() => setShown(shown + ROWS_AT_ONCE)}
        >
          Show more trades
        </Button>
      )}
      {trades.length < fillCount && (
        <p className="text-sm text-muted-foreground">
          Only the first {formatCount(trades.length)} of {formatCount(fillCount)} trades are
          registered. All of them are in the run’s results.
        </p>
      )}
    </div>
  )
}
