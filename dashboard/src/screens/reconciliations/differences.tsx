import type { BalanceDifference, FillDifference, PositionDifference } from '@/api/reconciliations'
import { type Column, DataTable } from '@/components/DataTable'
import { Badge } from '@/components/ui/badge'
import { formatChange, formatDifference, formatExactAmount, formatMoment } from '@/lib/format'

const BALANCE_COLUMNS: readonly Column<BalanceDifference>[] = [
  { title: 'Asset', cell: (row) => row.asset },
  { title: 'Venue', cell: (row) => formatExactAmount(row.venue), isNumeric: true },
  { title: 'Ledger', cell: (row) => formatExactAmount(row.ledger), isNumeric: true },
  {
    title: 'Venue less Ledger',
    cell: (row) => formatDifference(row.venue, row.ledger),
    isNumeric: true,
  },
]

const FILL_COLUMNS: readonly Column<FillDifference>[] = [
  { title: 'Time', cell: (row) => formatMoment(row.filled_at) },
  {
    title: 'Venue fill ID',
    cell: (row) => <span className="font-mono">{row.venue_fill_id}</span>,
  },
  { title: 'Problem', cell: (row) => <Badge variant="destructive">{problem(row)}</Badge> },
  { title: 'At the Venue', cell: (row) => <Changes of={row.venue} />, isNumeric: true },
  { title: 'In the Ledger', cell: (row) => <Changes of={row.ledger} />, isNumeric: true },
]

const POSITION_COLUMNS: readonly Column<PositionDifference>[] = [
  { title: 'Symbol', cell: (row) => row.symbol },
  { title: 'Exposure', cell: (row) => formatExactAmount(row.gateway), isNumeric: true },
  { title: 'Ledger', cell: (row) => formatExactAmount(row.ledger), isNumeric: true },
  {
    title: 'Exposure less Ledger',
    cell: (row) => formatDifference(row.gateway, row.ledger),
    isNumeric: true,
  },
]

interface DifferencesProps<Row> {
  rows: readonly Row[]
}

export function BalanceDifferences({ rows }: DifferencesProps<BalanceDifference>) {
  return (
    <DataTable
      title="Balances per Asset"
      columns={BALANCE_COLUMNS}
      rows={rows}
      rowKey={(row) => row.asset}
      emptyText="All balances are equal"
    />
  )
}

export function FillDifferences({ rows }: DifferencesProps<FillDifference>) {
  return (
    <DataTable
      title="Unmatched fills"
      columns={FILL_COLUMNS}
      rows={rows}
      rowKey={(row) => row.venue_fill_id}
      emptyText="All fills match"
    />
  )
}

export function PositionDifferences({ rows }: DifferencesProps<PositionDifference>) {
  return (
    <DataTable
      title="Positions"
      columns={POSITION_COLUMNS}
      rows={rows}
      rowKey={(row) => row.symbol}
      emptyText="All positions are equal"
    />
  )
}

function problem({ venue, ledger }: FillDifference): string {
  if (!venue) {
    return 'Missing at the Venue'
  }
  return ledger ? 'Other amounts' : 'Missing in the Ledger'
}

/** What a fill and its fee added to each Asset on one side. */
function Changes({ of: changes }: { of: FillDifference['venue'] }) {
  if (!changes) {
    return 'None'
  }
  return (
    <div className="flex flex-col">
      {Object.entries(changes).map(([asset, amount]) => (
        <span key={asset}>
          {asset} {formatChange(amount)}
        </span>
      ))}
    </div>
  )
}
