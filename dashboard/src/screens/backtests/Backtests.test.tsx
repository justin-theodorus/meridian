import { screen, waitFor, within } from '@testing-library/react'
import { beforeEach, expect, test } from 'vitest'
import type { Backtest, BacktestDetail } from '@/api/backtests'
import { FakeGateway } from '@/test/fake-gateway'
import { renderApp } from '@/test/render-app'
import { FIRST_ACCOUNT } from '@/test/samples'

const LIST = 'GET /v1/backtests?limit=50'
const BACKTEST: Backtest = {
  id: 'run-1',
  created_at: '2026-12-27T08:00:00Z',
  strategy: 'JoinBestPrices',
  params: { order_quantity: 1000000 },
  symbols: ['BTCUSDT', 'ETHUSDT'],
  tape_start: '2024-01-01T00:00:00Z',
  tape_end: '2024-01-01T01:00:00Z',
  queue_model: 'pessimistic',
  tape_hash: '0123456789abcdef',
  output_hash: 'fedcba9876543210',
  summary: {
    maker_fee_rate: '0.00015',
    taker_fee_rate: '0.001',
    latency_ns: 2_500_000,
    pnl: '-12.5',
    max_drawdown: '20.25',
    sharpe: null,
    turnover: '1234.5',
    fees: '0.1',
    fill_ratio: 0.5,
    orders: 1200,
    refused_orders: 3,
    fills: 1,
    tape_records: 60,
    gaps: 0,
  },
  results_location: '/results/run',
}
const DETAIL: BacktestDetail = {
  ...BACKTEST,
  pnl_curve: [
    { timestamp: '2024-01-01T00:00:00Z', pnl: '0', drawdown: '0' },
    { timestamp: '2024-01-01T00:30:00Z', pnl: '7.75', drawdown: '0' },
    { timestamp: '2024-01-01T01:00:00Z', pnl: '-12.5', drawdown: '20.25' },
  ],
  trades: [trade(1)],
}

let gateway: FakeGateway

beforeEach(() => {
  gateway = new FakeGateway().install()
  gateway.accounts = [FIRST_ACCOUNT]
  gateway.isSignedIn = true
})

function trade(number: number): BacktestDetail['trades'][number] {
  return {
    fill_id: `${number}-0`,
    timestamp: '2024-01-01T00:30:00Z',
    symbol: 'BTCUSDT',
    side: 'SELL',
    price: '60000.5',
    quantity: '0.25',
    fee: '0.1',
  }
}

function list(backtests: Backtest[], path = LIST) {
  gateway.answers.set(path, () => Response.json(backtests))
}

function show(changes: Partial<BacktestDetail> = {}) {
  gateway.answers.set('GET /v1/backtests/run-1', () => Response.json({ ...DETAIL, ...changes }))
}

function open(path = '') {
  window.location.hash = `#/accounts/${FIRST_ACCOUNT.id}/backtests${path}`
  return renderApp()
}

const region = (name: string) => screen.findByRole('region', { name })

test('runs are listed with their Queue model and output hash, and open from there', async () => {
  list([BACKTEST])
  show()
  const user = open()

  const row = await screen.findByRole('row', { name: /JoinBestPrices/ })
  expect(row).toHaveTextContent('order_quantity=1000000')
  expect(row).toHaveTextContent('BTCUSDT, ETHUSDT')
  expect(row).toHaveTextContent('pessimistic-12.5020.2550%fedcba9876543210')

  await user.click(within(row).getByRole('link', { name: 'JoinBestPrices' }))
  expect(await screen.findByRole('heading', { name: 'JoinBestPrices' })).toBeVisible()

  await user.click(screen.getByRole('link', { name: 'All Backtests' }))
  expect(await screen.findByRole('row', { name: /JoinBestPrices/ })).toBeVisible()
})

test('a run shows its figures, what it ran on, its curve, drawdown and trades', async () => {
  show()
  open('/run-1')

  const run = await region('Run')
  expect(run).toHaveTextContent('Queue modelpessimistic')
  expect(run).toHaveTextContent('Output hashfedcba9876543210')
  expect(run).toHaveTextContent('Tape hash0123456789abcdef')
  expect(run).toHaveTextContent('maker 0.015%, taker 0.1%')
  expect(run).toHaveTextContent('Latency2.5 ms')
  expect(run).toHaveTextContent('/results/run')
  const result = await region('Result')
  expect(result).toHaveTextContent('P&L after fees-12.50')
  expect(result).toHaveTextContent('Max drawdown20.25')
  expect(result).toHaveTextContent('Sharpe-')
  expect(result).toHaveTextContent('1,200 (3 refused)')
  for (const chart of ['P&L curve', 'Drawdown']) {
    const curve = (await region(chart)).querySelector('.recharts-area-curve')
    // One move and two lines, for three points.
    expect(curve?.getAttribute('d')).toMatch(/^M[^L]+L[^L]+L[^L]+$/)
  }
  expect(within(await region('Trades')).getByRole('row', { name: /BTCUSDT/ })).toHaveTextContent(
    'BTCUSDTSell60,000.50.250.1',
  )
  expect(screen.queryByText(/Only the first/)).not.toBeInTheDocument()
})

test('a long trade list is shown in parts and says when it is not complete', async () => {
  show({
    trades: Array.from({ length: 150 }, (_, index) => trade(index)),
    summary: { ...BACKTEST.summary, fills: 9000 },
  })
  const user = open('/run-1')

  const trades = await region('Trades')
  expect(within(trades).getAllByRole('row', { name: /BTCUSDT/ })).toHaveLength(100)
  await user.click(screen.getByRole('button', { name: 'Show more trades' }))
  expect(within(trades).getAllByRole('row', { name: /BTCUSDT/ })).toHaveLength(150)
  expect(screen.queryByRole('button', { name: 'Show more trades' })).not.toBeInTheDocument()
  expect(screen.getByText(/Only the first 150 of 9,000 trades/)).toBeVisible()
})

test('a run without trades or a curve says so', async () => {
  show({ trades: [], pnl_curve: [], summary: { ...BACKTEST.summary, fills: 0 } })
  open('/run-1')

  expect(await screen.findByText('No trades')).toBeVisible()
  expect(screen.getAllByText('The run was too short for a curve')).toHaveLength(2)
})

test('older runs are read on request', async () => {
  const page = Array.from({ length: 50 }, (_, index) => ({ ...BACKTEST, id: `run-${index}` }))
  list(page)
  list([{ ...BACKTEST, id: 'old', strategy: 'Oldest' }], `${LIST}&before=run-49`)
  const user = open()

  await user.click(await screen.findByRole('button', { name: 'Show older Backtests' }))

  expect(await screen.findByRole('row', { name: /Oldest/ })).toBeVisible()
  await waitFor(() =>
    expect(screen.queryByRole('button', { name: 'Show older Backtests' })).not.toBeInTheDocument(),
  )
})

test('a User without runs is told so', async () => {
  list([])
  open()
  expect(await screen.findByText('No Backtests yet')).toBeVisible()
})

test('a run that cannot be read is reported with the gateway’s reason', async () => {
  gateway.answers.set('GET /v1/backtests/run-1', () =>
    Response.json({ detail: 'Backtest not found' }, { status: 404 }),
  )
  open('/run-1')

  expect(await screen.findByRole('alert')).toHaveTextContent('Backtest not found')
})
