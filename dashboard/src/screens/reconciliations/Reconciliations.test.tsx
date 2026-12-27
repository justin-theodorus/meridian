import { screen, within } from '@testing-library/react'
import { beforeEach, expect, test } from 'vitest'
import type { Reconciliation } from '@/api/reconciliations'
import { FakeGateway } from '@/test/fake-gateway'
import { renderApp } from '@/test/render-app'
import { FIRST_ACCOUNT, SECOND_ACCOUNT } from '@/test/samples'

const PATH = `/v1/accounts/${SECOND_ACCOUNT.id}/reconciliations`
const PAGE = `#/accounts/${SECOND_ACCOUNT.id}/reconciliations`

const CLEAN: Reconciliation = {
  id: '33333333-0000-4000-8000-000000000000',
  source: 'venue_api',
  period_started_at: '2026-12-02T00:00:00Z',
  created_at: '2026-12-27T08:00:00Z',
  is_clean: true,
  matched_fills: 12,
  earlier_fills: 0,
  differences: { balances: [], fills: [], positions: [] },
}
const DRIFTED: Reconciliation = {
  ...CLEAN,
  id: '44444444-0000-4000-8000-000000000000',
  source: 'csv',
  is_clean: false,
  earlier_fills: 1,
  differences: {
    balances: [{ asset: 'BTC', venue: '1.4000000001', ledger: '1.5' }],
    fills: [
      {
        venue_fill_id: 'BTCUSDT-1-1',
        filled_at: '2026-12-27T07:00:00Z',
        venue: null,
        ledger: { BTC: '0.1', USDT: '-5000' },
      },
      {
        venue_fill_id: 'BTCUSDT-2-1',
        filled_at: '2026-12-27T07:01:00Z',
        venue: { BTC: '0.3' },
        ledger: null,
      },
      {
        venue_fill_id: 'BTCUSDT-3-1',
        filled_at: '2026-12-27T07:02:00Z',
        venue: { USDT: '11999.2' },
        ledger: { USDT: '11999' },
      },
    ],
    positions: [{ symbol: 'BTCUSDT', gateway: '0.5', ledger: '0.4' }],
  },
}

let gateway: FakeGateway
/** The body of each Reconciliation that the page has started. */
let started: RequestInit['body'][]

beforeEach(() => {
  gateway = new FakeGateway().install()
  gateway.accounts = [FIRST_ACCOUNT, SECOND_ACCOUNT]
  gateway.isSignedIn = true
  started = []
})

function answerRunsWith(report: Reconciliation) {
  gateway.answers.set(`POST ${PATH}`, (body) => {
    started.push(body)
    return Response.json(report, { status: 201 })
  })
  gateway.answers.set(`GET ${PATH}/${report.id}`, () => Response.json(report))
}

function refuseRunsWith(status: number, detail: unknown) {
  gateway.answers.set(`POST ${PATH}`, () => Response.json({ detail }, { status }))
}

async function open(hash = PAGE) {
  window.location.hash = hash
  const user = renderApp()
  await screen.findByRole('heading', { name: 'Reconciliations' })
  return user
}

const pullButton = () => screen.getByRole('button', { name: 'Pull from the Venue' })
const uploadButton = () => screen.getByRole('button', { name: 'Compare the CSV' })
const csv = (content = 'record,asset') => new File([content], 'venue.csv', { type: 'text/csv' })
const row = (table: string, name: RegExp) =>
  within(screen.getByRole('region', { name: table })).getByRole('row', { name })

test('a pull from the Venue without differences is shown as clean', async () => {
  answerRunsWith(CLEAN)
  const user = await open()

  await user.click(pullButton())

  expect(await screen.findByText(/Running/)).toBeVisible()
  expect(pullButton()).toBeDisabled()
  expect(uploadButton()).toBeDisabled()
  expect(await screen.findByText('Clean: no differences')).toBeVisible()
  expect(screen.getByText(/12 fills match/)).toBeVisible()
  expect(screen.queryByRole('table')).not.toBeInTheDocument()
  expect(started).toEqual([undefined])
  expect(pullButton()).toBeEnabled()
})

test('a CSV is uploaded as it is', async () => {
  answerRunsWith(DRIFTED)
  const user = await open()
  expect(uploadButton()).toBeDisabled()
  const file = csv()

  await user.upload(screen.getByLabelText('CSV of the Venue’s records'), file)
  await user.click(uploadButton())

  expect(await screen.findByText('5 differences')).toBeVisible()
  expect(started).toEqual([file])
  // A changed file has to be chosen again, or the browser refuses to read it.
  expect(uploadButton()).toBeDisabled()
})

test('every difference is listed with both sides', async () => {
  answerRunsWith(DRIFTED)
  await open(`${PAGE}/${DRIFTED.id}`)

  expect(await screen.findByText('5 differences')).toBeVisible()
  expect(row('Balances per Asset', /BTC/)).toHaveTextContent('BTC1.40000000011.5-0.0999999999')
  expect(row('Unmatched fills', /BTCUSDT-1-1/)).toHaveTextContent(
    /Missing at the VenueNoneBTC \+0\.1USDT -5,000$/,
  )
  expect(row('Unmatched fills', /BTCUSDT-2-1/)).toHaveTextContent(
    /Missing in the LedgerBTC \+0\.3None$/,
  )
  expect(row('Unmatched fills', /BTCUSDT-3-1/)).toHaveTextContent(
    /Other amountsUSDT \+11,999\.2USDT \+11,999$/,
  )
  expect(row('Positions', /BTCUSDT/)).toHaveTextContent('BTCUSDT0.50.4+0.1')
  expect(screen.getByText(/1 earlier fill/)).toBeVisible()
  expect(screen.queryByText(/Clean/)).not.toBeInTheDocument()
})

test('a finished run leaves a link to its report', async () => {
  answerRunsWith(CLEAN)
  const user = await open()

  await user.click(pullButton())
  await screen.findByText('Clean: no differences')

  expect(window.location.hash).toBe(`${PAGE}/${CLEAN.id}`)
})

test('a run goes on while another screen is open', async () => {
  answerRunsWith(CLEAN)
  const user = await open()

  await user.click(pullButton())
  await user.click(screen.getByRole('link', { name: 'Balances' }))
  await screen.findByRole('heading', { name: 'Balances' })
  await user.click(screen.getByRole('link', { name: 'Reconciliations' }))

  expect(await screen.findByText('Clean: no differences')).toBeVisible()
  expect(started).toHaveLength(1)
  expect(window.location.hash).toBe(`${PAGE}/${CLEAN.id}`)
})

test('a new run takes the earlier report away', async () => {
  answerRunsWith(CLEAN)
  const user = await open()
  await user.click(pullButton())
  await screen.findByText('Clean: no differences')

  refuseRunsWith(503, 'The Venue does not answer')
  await user.click(pullButton())

  expect(await screen.findByRole('alert')).toHaveTextContent('The Venue does not answer')
  expect(screen.queryByText('Clean: no differences')).not.toBeInTheDocument()
})

test('a second run replaces the report and its link', async () => {
  answerRunsWith(CLEAN)
  const user = await open()
  await user.click(pullButton())
  await screen.findByText('Clean: no differences')

  answerRunsWith(DRIFTED)
  await user.click(pullButton())

  expect(await screen.findByText('5 differences')).toBeVisible()
  expect(screen.queryByText('Clean: no differences')).not.toBeInTheDocument()
  expect(window.location.hash).toBe(`${PAGE}/${DRIFTED.id}`)
})

test('the wrong lines of a CSV are listed', async () => {
  refuseRunsWith(422, ['line 2: amount: must be a number', 'line 3: a second balance'])
  const user = await open()

  await user.upload(screen.getByLabelText('CSV of the Venue’s records'), csv())
  await user.click(uploadButton())

  const problems = within(await screen.findByRole('alert')).getAllByRole('listitem')
  expect(problems.map((each) => each.textContent)).toEqual([
    'line 2: amount: must be a number',
    'line 3: a second balance',
  ])
})

test('a CSV that is too large is not sent', async () => {
  const user = await open()

  await user.upload(
    screen.getByLabelText('CSV of the Venue’s records'),
    csv('x'.repeat(1024 * 1024 + 1)),
  )

  expect(await screen.findByRole('alert')).toHaveTextContent('larger than 1 MiB')
  expect(screen.getByLabelText('CSV of the Venue’s records')).toHaveAccessibleDescription(
    /larger than 1 MiB/,
  )
  expect(uploadButton()).toBeDisabled()
})

test('a run without an answer can be repeated', async () => {
  const user = await open()
  gateway.isReachable = false

  await user.click(pullButton())

  expect(await screen.findByRole('alert')).toHaveTextContent('No usable answer')
  expect(pullButton()).toBeEnabled()
})

test('a report that does not exist is reported', async () => {
  gateway.answers.set(`GET ${PATH}/unknown`, () =>
    Response.json({ detail: 'Reconciliation not found' }, { status: 404 }),
  )
  await open(`${PAGE}/unknown`)

  expect(await screen.findByRole('alert')).toHaveTextContent('Reconciliation not found')
})

test('an Account on the Simulator has nothing to reconcile', async () => {
  await open(`#/accounts/${FIRST_ACCOUNT.id}/reconciliations`)

  expect(screen.getByText('Nothing to reconcile')).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Pull from the Venue' })).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Compare the CSV' })).not.toBeInTheDocument()
})
