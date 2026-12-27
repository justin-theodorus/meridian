import type { Fill } from '@/api/account-stream'
import { type Column, DataTable } from '@/components/DataTable'
import { SideBadge } from '@/components/SideBadge'
import { formatAmount, formatMoment } from '@/lib/format'

const COLUMNS: readonly Column<Fill>[] = [
  { title: 'Filled', cell: (row) => formatMoment(row.filled_at) },
  { title: 'Symbol', cell: (row) => row.symbol },
  { title: 'Side', cell: (row) => <SideBadge side={row.side} /> },
  { title: 'Price', cell: (row) => formatAmount(row.price), isNumeric: true },
  { title: 'Quantity', cell: (row) => formatAmount(row.quantity), isNumeric: true },
  { title: 'Fee', cell: (row) => `${formatAmount(row.fee)} ${row.fee_asset}`, isNumeric: true },
]

export function FillsTable(props: { fills: readonly Fill[]; isLoading: boolean }) {
  return (
    <DataTable
      title="Recent fills"
      columns={COLUMNS}
      rows={props.fills.toReversed()}
      rowKey={(row) => row.venue_fill_id}
      emptyText="No fills"
      isLoading={props.isLoading}
    />
  )
}
