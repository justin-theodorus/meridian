import { expect, test } from '@playwright/test'
import { post, signIn } from './session.ts'

const RUN = {
  strategy: 'SmokeStrategy',
  params: { order_quantity: 1_000_000 },
  symbols: ['BTCUSDT'],
  tape_start: '2024-01-01T00:00:00Z',
  tape_end: '2024-01-01T02:00:00Z',
  queue_model: 'pessimistic',
  tape_hash: '0123456789abcdef',
  output_hash: 'fedcba9876543210',
  summary: {
    maker_fee_rate: '0',
    taker_fee_rate: '0',
    latency_ns: 0,
    pnl: '-12.5',
    max_drawdown: '20.25',
    sharpe: null,
    turnover: '100',
    fees: '0',
    fill_ratio: 0.5,
    orders: 2,
    refused_orders: 0,
    fills: 1,
    tape_records: 60,
    gaps: 0,
  },
  results_location: '/results/smoke',
  pnl_curve: [
    { timestamp: '2024-01-01T00:00:00Z', pnl: '0', drawdown: '0' },
    { timestamp: '2024-01-01T01:00:00Z', pnl: '7.75', drawdown: '0' },
    { timestamp: '2024-01-01T02:00:00Z', pnl: '-12.5', drawdown: '20.25' },
  ],
  trades: [
    {
      fill_id: '7-0',
      timestamp: '2024-01-01T01:00:00Z',
      symbol: 'BTCUSDT',
      side: 'BUY',
      price: '60000',
      quantity: '0.5',
      fee: '0',
    },
  ],
}

test('a registered Backtest is listed and opens with its curve, drawdown and trades', async ({
  page,
}) => {
  const problems: string[] = []
  page.on('pageerror', (error) => problems.push(error.message))
  page.on('console', (message) => {
    if (message.text().includes('Content Security Policy')) {
      problems.push(message.text())
    }
  })
  await signIn(page)
  const { id } = await post<{ id: string }>(page, '/v1/accounts', { venue: 'simulator' })
  await post(page, '/v1/backtests', RUN)
  await page.reload()
  await page.goto(`/#/accounts/${id}/overview`)
  await page.getByRole('link', { name: 'Backtests' }).click()
  const row = page.getByRole('row', { name: /SmokeStrategy/ })
  await expect(row).toContainText('pessimistic')
  await expect(row).toContainText('fedcba9876543210')
  await row.getByRole('link').click()

  const region = (name: string) => page.getByRole('region', { name, exact: true })
  await expect(region('Run')).toContainText('fedcba9876543210')
  await expect(region('Trades').getByRole('row', { name: /BTCUSDT/ })).toContainText('60,000')
  await expect(region('Drawdown').locator('.recharts-area-curve')).toBeVisible()
  const plot = region('P&L curve').locator('.recharts-surface').first()
  await expect(plot.locator('.recharts-area-curve')).toBeVisible()
  await plot.hover()
  await expect(region('P&L curve')).toContainText('7.75')
  expect(problems).toEqual([])
})
