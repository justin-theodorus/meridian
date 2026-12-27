import { ArrowLeft, CircleAlert } from 'lucide-react'
import { Link, useParams } from 'react-router'
import { useBacktest } from '@/api/backtests'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { CurveCharts } from '@/screens/backtests/CurveCharts'
import { RunFacts } from '@/screens/backtests/RunFacts'
import { TradesTable } from '@/screens/backtests/TradesTable'

export default function BacktestView() {
  const { backtestId = '' } = useParams()
  const { data: backtest, error } = useBacktest(backtestId)
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-col items-start gap-2">
        <Button variant="ghost" size="sm" asChild>
          <Link to="..">
            <ArrowLeft data-icon="inline-start" />
            All Backtests
          </Link>
        </Button>
        <h1 className="font-heading text-xl font-semibold">{backtest?.strategy ?? 'Backtest'}</h1>
      </div>
      {error && (
        <Alert variant="destructive">
          <CircleAlert />
          <AlertTitle>The Backtest could not be read</AlertTitle>
          <AlertDescription>{error.message}</AlertDescription>
        </Alert>
      )}
      {!backtest && !error && <Skeleton className="h-96 w-full" />}
      {backtest && (
        <>
          <RunFacts backtest={backtest} />
          <CurveCharts curve={backtest.pnl_curve} />
          <TradesTable trades={backtest.trades} fillCount={backtest.summary.fills} />
        </>
      )}
    </div>
  )
}
