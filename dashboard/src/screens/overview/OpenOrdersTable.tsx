import type { Order } from '@/api/account-stream'
import { type Column, DataTable } from '@/components/DataTable'
import { SideBadge } from '@/components/SideBadge'
import { Badge } from '@/components/ui/badge'
import { formatAmount, formatMoment } from '@/lib/format'

const COLUMNS: readonly Column<Order>[] = [
  { title: 'Submitted', cell: (row) => formatMoment(row.created_at) },
  { title: 'Symbol', cell: (row) => row.symbol },
  { title: 'Side', cell: (row) => <SideBadge side={row.side} /> },
  { title: 'Type', cell: (row) => `${row.type} ${row.time_in_force}` },
  {
    title: 'Price',
    cell: (row) => (row.price === null ? 'Market' : formatAmount(row.price)),
    isNumeric: true,
  },
  { title: 'Quantity', cell: (row) => formatAmount(row.quantity), isNumeric: true },
  { title: 'Filled', cell: (row) => formatAmount(row.filled_quantity), isNumeric: true },
  { title: 'Status', cell: (row) => <Badge variant="secondary">{row.status}</Badge> },
]

export function OpenOrdersTable(props: { orders: readonly Order[]; isLoading: boolean }) {
  return (
    <DataTable
      title="Open Orders"
      columns={COLUMNS}
      rows={props.orders.toReversed()}
      rowKey={(row) => row.id}
      emptyText="No open Orders"
      isLoading={props.isLoading}
    />
  )
}
