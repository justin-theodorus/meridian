import type { CombinedAsset, CombinedBalances } from '@/api/balances'
import { type Column, DataTable } from '@/components/DataTable'
import { Badge } from '@/components/ui/badge'
import { formatAmount, formatMoney, formatRate } from '@/lib/format'

const COLUMNS: readonly Column<CombinedAsset>[] = [
  { title: 'Asset', cell: (row) => <AssetName row={row} /> },
  { title: 'Holding', cell: (row) => formatAmount(row.holding), isNumeric: true },
  {
    title: 'SGD per unit',
    cell: (row) => (row.rate === null ? 'No rate' : formatRate(row.rate)),
    isNumeric: true,
  },
  {
    title: 'Value in SGD',
    cell: (row) => (row.value === null ? '-' : formatMoney(row.value)),
    isNumeric: true,
  },
]

interface CombinedAssetsTableProps {
  /** Undefined until they are read. */
  combined: CombinedBalances | undefined
  hasFailed: boolean
}

export function CombinedAssetsTable({ combined, hasFailed }: CombinedAssetsTableProps) {
  return (
    <DataTable
      title="All Accounts by Asset"
      columns={COLUMNS}
      rows={combined?.assets ?? []}
      rowKey={(row) => row.asset}
      emptyText={combined ? 'No balances' : 'Not available'}
      isLoading={!combined && !hasFailed}
    />
  )
}

function AssetName({ row }: { row: CombinedAsset }) {
  return (
    <span className="flex items-center gap-2">
      {row.asset}
      {row.assumed_equal_to && (
        <Badge variant="outline">Assumed to be 1.00 {row.assumed_equal_to}</Badge>
      )}
    </span>
  )
}
