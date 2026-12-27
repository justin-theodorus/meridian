import { CircleAlert } from 'lucide-react'
import { Link } from 'react-router'
import { type Backtest, useBacktests } from '@/api/backtests'
import { type Column, DataTable } from '@/components/DataTable'
import { Pnl } from '@/components/Pnl'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { formatMoment, formatMoney, formatPercent } from '@/lib/format'
import { formatParams } from '@/screens/backtests/params'

const COLUMNS: readonly Column<Backtest>[] = [
  {
    title: 'Strategy',
    cell: (row) => (
      <Link to={row.id} className="font-medium underline underline-offset-4">
        {row.strategy}
      </Link>
    ),
  },
  {
    title: 'Parameters',
    cell: (row) => {
      const text = formatParams(row.params)
      return (
        <span className="line-clamp-3 min-w-48 break-words whitespace-normal" title={text}>
          {text}
        </span>
      )
    },
  },
  { title: 'Symbols', cell: (row) => row.symbols.join(', ') },
  { title: 'Queue model', cell: (row) => row.queue_model },
  { title: 'P&L', cell: (row) => <Pnl value={row.summary.pnl} />, isNumeric: true },
  {
    title: 'Max drawdown',
    cell: (row) => formatMoney(row.summary.max_drawdown),
    isNumeric: true,
  },
  { title: 'Fill ratio', cell: (row) => formatPercent(row.summary.fill_ratio), isNumeric: true },
  { title: 'Output hash', cell: (row) => <span className="font-mono">{row.output_hash}</span> },
  { title: 'Registered', cell: (row) => formatMoment(row.created_at) },
]

export function BacktestList() {
  const { data, error, isPending, hasNextPage, isFetchingNextPage, fetchNextPage } = useBacktests()
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-col gap-1">
        <h1 className="font-heading text-xl font-semibold">Backtests</h1>
        <p className="text-sm text-muted-foreground">
          All of your registered runs, whichever Account is selected. The Backtest command registers
          a run when MERIDIAN_GATEWAY_URL and MERIDIAN_API_KEY are set.
        </p>
      </div>
      {error && (
        <Alert variant="destructive">
          <CircleAlert />
          <AlertTitle>Backtests could not be read</AlertTitle>
          <AlertDescription>
            {error.message}. The list may be missing or out of date.
          </AlertDescription>
        </Alert>
      )}
      <DataTable
        title="Registered Backtests"
        columns={COLUMNS}
        rows={data?.pages.flat() ?? []}
        rowKey={(row) => row.id}
        emptyText={data ? 'No Backtests yet' : 'Not available'}
        isLoading={isPending}
      />
      {hasNextPage && (
        <Button
          variant="outline"
          className="self-center"
          disabled={isFetchingNextPage}
          onClick={() => void fetchNextPage()}
        >
          Show older Backtests
        </Button>
      )}
    </div>
  )
}
