import type { ReactNode } from 'react'
import type { Backtest } from '@/api/backtests'
import { Pnl } from '@/components/Pnl'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import {
  formatAmount,
  formatCount,
  formatFeeRate,
  formatMoment,
  formatMoney,
  formatPercent,
} from '@/lib/format'
import { formatParams } from '@/screens/backtests/params'

const NS_PER_MS = 1_000_000

/** The figures of a run, and what it takes to repeat it. */
export function RunFacts({ backtest }: { backtest: Backtest }) {
  const { summary } = backtest
  return (
    <div className="grid gap-6 lg:grid-cols-2">
      <Facts title="Result">
        <Fact name="P&L after fees">
          <Pnl value={summary.pnl} />
        </Fact>
        <Fact name="Max drawdown">{formatMoney(summary.max_drawdown)}</Fact>
        <Fact name="Sharpe">{summary.sharpe === null ? '-' : summary.sharpe.toFixed(2)}</Fact>
        <Fact name="Turnover">{formatMoney(summary.turnover)}</Fact>
        <Fact name="Fees">{formatMoney(summary.fees)}</Fact>
        <Fact name="Fill ratio">{formatPercent(summary.fill_ratio)}</Fact>
        <Fact name="Orders">
          {formatCount(summary.orders)} ({formatCount(summary.refused_orders)} refused)
        </Fact>
        <Fact name="Fills">{formatCount(summary.fills)}</Fact>
      </Facts>
      <Facts title="Run">
        <Fact name="Queue model">{backtest.queue_model}</Fact>
        <Fact name="Output hash" isCode>
          {backtest.output_hash}
        </Fact>
        <Fact name="Tape hash" isCode>
          {backtest.tape_hash}
        </Fact>
        <Fact name="Symbols">{backtest.symbols.join(', ')}</Fact>
        <Fact name="Parameters">{formatParams(backtest.params)}</Fact>
        <Fact name="Tape range">
          {formatMoment(backtest.tape_start)} to {formatMoment(backtest.tape_end)}
        </Fact>
        <Fact name="Market records">
          {formatCount(summary.tape_records)} ({formatCount(summary.gaps)} Gaps)
        </Fact>
        <Fact name="Fee rates">
          maker {formatFeeRate(summary.maker_fee_rate)}, taker{' '}
          {formatFeeRate(summary.taker_fee_rate)}
        </Fact>
        <Fact name="Latency">{formatAmount(String(summary.latency_ns / NS_PER_MS))} ms</Fact>
        <Fact name="Results on the machine that ran it" isCode>
          {backtest.results_location}
        </Fact>
      </Facts>
    </div>
  )
}

function Facts({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Card role="region" aria-label={title}>
      <CardHeader>
        <CardTitle>{title}</CardTitle>
      </CardHeader>
      <CardContent>
        <dl className="flex flex-col gap-2">{children}</dl>
      </CardContent>
    </Card>
  )
}

interface FactProps {
  name: string
  isCode?: boolean
  children: ReactNode
}

function Fact({ name, isCode = false, children }: FactProps) {
  return (
    <div className="flex justify-between gap-4">
      <dt className="shrink-0 text-muted-foreground">{name}</dt>
      <dd className={isCode ? 'font-mono break-all' : 'text-right break-words tabular-nums'}>
        {children}
      </dd>
    </div>
  )
}
