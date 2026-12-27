import type { Position } from '@/api/account-stream'
import { type Column, DataTable } from '@/components/DataTable'
import { Pnl } from '@/components/Pnl'
import { formatAmount } from '@/lib/format'

const COLUMNS: readonly Column<Position>[] = [
  { title: 'Symbol', cell: (row) => row.symbol },
  { title: 'Quantity', cell: (row) => formatAmount(row.quantity), isNumeric: true },
  { title: 'Average cost', cell: (row) => orDash(row.average_cost), isNumeric: true },
  { title: 'Valued at', cell: (row) => orDash(row.valuation_price), isNumeric: true },
  { title: 'Open buys', cell: (row) => formatAmount(row.open_buy_quantity), isNumeric: true },
  { title: 'Open sells', cell: (row) => formatAmount(row.open_sell_quantity), isNumeric: true },
  { title: 'Unrealized', cell: (row) => <Pnl value={row.unrealized_pnl} />, isNumeric: true },
  {
    title: 'Realized today',
    cell: (row) => <Pnl value={row.realized_pnl_today} />,
    isNumeric: true,
  },
]

export function PositionsTable(props: { positions: readonly Position[]; isLoading: boolean }) {
  return (
    <DataTable
      title="Positions"
      columns={COLUMNS}
      rows={props.positions}
      rowKey={(row) => row.symbol}
      emptyText="No positions"
      isLoading={props.isLoading}
    />
  )
}

function orDash(value: string | null): string {
  return value === null ? '-' : formatAmount(value)
}
