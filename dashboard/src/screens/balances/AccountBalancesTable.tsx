import type { AssetBalance } from '@/api/balances'
import { type Column, DataTable } from '@/components/DataTable'
import { Pnl } from '@/components/Pnl'
import { formatAmount } from '@/lib/format'

const COLUMNS: readonly Column<AssetBalance>[] = [
  { title: 'Asset', cell: (row) => row.asset },
  { title: 'Holding', cell: (row) => formatAmount(row.holding), isNumeric: true },
  { title: 'Fees paid', cell: (row) => formatAmount(row.fees), isNumeric: true },
  { title: 'Realized P&L', cell: (row) => <Pnl value={row.realized_pnl} />, isNumeric: true },
]

interface AccountBalancesTableProps {
  /** Undefined until they are read. */
  balances: readonly AssetBalance[] | undefined
  hasFailed: boolean
}

export function AccountBalancesTable({ balances, hasFailed }: AccountBalancesTableProps) {
  return (
    <DataTable
      title="This Account"
      columns={COLUMNS}
      rows={balances ?? []}
      rowKey={(row) => row.asset}
      emptyText={balances ? 'No balances' : 'Not available'}
      isLoading={!balances && !hasFailed}
    />
  )
}
