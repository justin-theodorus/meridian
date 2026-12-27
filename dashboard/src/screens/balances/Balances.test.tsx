import { screen, within } from '@testing-library/react'
import { beforeEach, expect, test } from 'vitest'
import type { CombinedAsset, CombinedBalances } from '@/api/balances'
import { FakeGateway } from '@/test/fake-gateway'
import { renderApp } from '@/test/render-app'
import { FIRST_ACCOUNT, SECOND_ACCOUNT } from '@/test/samples'

const NO_RATE = { assumed_equal_to: null, rate: null, value: null }
const SGD: CombinedAsset = {
  asset: 'SGD',
  holding: '100.5',
  assumed_equal_to: null,
  rate: '1',
  value: '100.5',
}
const USDT: CombinedAsset = {
  asset: 'USDT',
  holding: '200',
  assumed_equal_to: 'USD',
  rate: '1.29911173446',
  value: '259.82',
}

let gateway: FakeGateway

beforeEach(() => {
  gateway = new FakeGateway().install()
  gateway.accounts = [FIRST_ACCOUNT, SECOND_ACCOUNT]
  gateway.isSignedIn = true
  hold(FIRST_ACCOUNT.id, [
    { asset: 'BTC', holding: '0.10000001', fees: '0.0001', realized_pnl: '0' },
    { asset: 'USDT', holding: '200', fees: '2.5', realized_pnl: '-12.5' },
  ])
  hold(SECOND_ACCOUNT.id, [])
  combine({})
})

function hold(accountId: string, balances: unknown) {
  gateway.answers.set(`GET /v1/accounts/${accountId}/balances`, () => Response.json(balances))
}

function combine(changes: Partial<CombinedBalances>) {
  const combined: CombinedBalances = {
    base_currency: 'SGD',
    total: '360.32',
    rate_date: '2026-12-24',
    are_rates_old: false,
    assets: [SGD, USDT],
    ...changes,
  }
  gateway.answers.set('GET /v1/combined-balances', () => Response.json(combined))
}

const row = (table: string, name: RegExp) =>
  within(screen.getByRole('region', { name: table })).findByRole('row', { name })
const total = () => screen.findByRole('group', { name: 'All Accounts in SGD' })

async function openBalances() {
  window.location.hash = `#/accounts/${FIRST_ACCOUNT.id}/balances`
  const user = renderApp()
  await screen.findByRole('heading', { name: 'Balances' })
  return user
}

test('balances are shown per Asset for the current Account', async () => {
  const user = await openBalances()

  expect(await row('This Account', /BTC/)).toHaveTextContent('BTC0.100000010.00010.00')
  expect(await row('This Account', /USDT/)).toHaveTextContent('USDT2002.5-12.50')

  await user.click(screen.getByRole('combobox', { name: 'Account' }))
  await user.click(await screen.findByRole('option', { name: /Binance testnet/ }))

  expect(await row('This Account', /No balances/)).toBeVisible()
})

test('the total in SGD comes with the date of its rates', async () => {
  await openBalances()

  expect(await screen.findByText('360.32 SGD')).toBeVisible()
  expect(await total()).toHaveTextContent('ECB reference rates of 24 Dec 2026')
  expect(await row('All Accounts by Asset', /^SGD/)).toHaveTextContent('SGD100.51100.50')
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  expect(screen.queryByText(/Not in the total/)).not.toBeInTheDocument()
})

test('USDT at 1.00 USD is labelled as an assumption', async () => {
  await openBalances()

  expect(await row('All Accounts by Asset', /USDT/)).toHaveTextContent('Assumed to be 1.00 USD')
  expect(await total()).toHaveTextContent('USDT is assumed to be worth 1.00 USD')
})

test('Assets without a rate are named as left out of the total', async () => {
  const coins = ['ADA', 'BNB', 'BTC', 'DOT', 'ETH', 'SOL', 'XRP']
  combine({
    assets: [SGD, ...coins.map((asset) => ({ ...NO_RATE, asset, holding: '1' }))],
  })
  await openBalances()

  expect(await screen.findByText(/Not in the total/)).toHaveTextContent(
    'because the ECB has no rate: ADA, BNB, BTC, DOT, ETH and 2 more',
  )
  expect(await row('All Accounts by Asset', /BTC/)).toHaveTextContent('BTC1No rate-')
})

test('without rates the holdings stay and the total is not available', async () => {
  combine({ total: null, rate_date: null, assets: [{ ...SGD, rate: null, value: null }] })
  await openBalances()

  expect(await screen.findByRole('alert')).toHaveTextContent('No exchange rates')
  expect(await total()).toHaveTextContent('Not available')
  expect(await row('All Accounts by Asset', /^SGD/)).toHaveTextContent('SGD100.5No rate-')
})

test('old rates are used with a warning', async () => {
  combine({ are_rates_old: true, rate_date: '2026-12-01' })
  await openBalances()

  expect(await screen.findByRole('alert')).toHaveTextContent('from 1 Dec 2026')
  expect(screen.getByText('360.32 SGD')).toBeVisible()
})

test('a Ledger that does not answer is reported with the gateway’s reason', async () => {
  const detail = 'The Ledger refused'
  const refuse = () => Response.json({ detail }, { status: 409 })
  gateway.answers.set(`GET /v1/accounts/${FIRST_ACCOUNT.id}/balances`, refuse)
  gateway.answers.set('GET /v1/combined-balances', refuse)
  await openBalances()

  expect(await screen.findByRole('alert')).toHaveTextContent(detail)
  expect(await row('This Account', /Not available/)).toBeVisible()
  expect(await total()).toHaveTextContent('Not available')
})
