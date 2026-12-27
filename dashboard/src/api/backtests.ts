import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { z } from 'zod'
import { request } from '@/api/client'

const REFRESH_MS = 10_000
export const BACKTESTS_PER_PAGE = 50

const summary = z.object({
  maker_fee_rate: z.string(),
  taker_fee_rate: z.string(),
  latency_ns: z.number(),
  pnl: z.string(),
  max_drawdown: z.string(),
  sharpe: z.number().nullable(),
  turnover: z.string(),
  fees: z.string(),
  fill_ratio: z.number().nullable(),
  orders: z.number(),
  refused_orders: z.number(),
  fills: z.number(),
  tape_records: z.number(),
  gaps: z.number(),
})

const backtest = z.object({
  id: z.string(),
  created_at: z.string(),
  strategy: z.string(),
  params: z.record(z.string(), z.unknown()),
  symbols: z.array(z.string()),
  tape_start: z.string(),
  tape_end: z.string(),
  queue_model: z.enum(['proportional', 'pessimistic']),
  tape_hash: z.string(),
  output_hash: z.string(),
  summary,
  results_location: z.string(),
})

const curvePoint = z.object({ timestamp: z.string(), pnl: z.string(), drawdown: z.string() })

const trade = z.object({
  fill_id: z.string(),
  timestamp: z.string(),
  symbol: z.string(),
  side: z.enum(['BUY', 'SELL']),
  price: z.string(),
  quantity: z.string(),
  fee: z.string(),
})

const backtestDetail = backtest.extend({
  pnl_curve: z.array(curvePoint),
  trades: z.array(trade),
})

export type Backtest = z.infer<typeof backtest>
export type BacktestDetail = z.infer<typeof backtestDetail>
export type CurvePoint = z.infer<typeof curvePoint>
export type Trade = z.infer<typeof trade>

/** The User's registered Backtests, the latest first, in pages. */
export function useBacktests() {
  return useInfiniteQuery({
    queryKey: ['backtests'],
    queryFn: ({ pageParam }) =>
      request(
        `/v1/backtests?limit=${BACKTESTS_PER_PAGE}${pageParam ? `&before=${pageParam}` : ''}`,
        z.array(backtest),
      ),
    initialPageParam: '',
    getNextPageParam: (page) => (page.length === BACKTESTS_PER_PAGE ? page.at(-1)?.id : undefined),
    refetchInterval: REFRESH_MS,
  })
}

/** One Backtest with its P&L curve and trades. */
export function useBacktest(id: string) {
  return useQuery({
    queryKey: ['backtest', id],
    queryFn: () => request(`/v1/backtests/${encodeURIComponent(id)}`, backtestDetail),
    // A registered Backtest never changes.
    staleTime: Infinity,
  })
}
