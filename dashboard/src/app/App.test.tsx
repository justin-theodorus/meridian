import { screen, waitFor, within } from '@testing-library/react'
import { beforeEach, expect, test } from 'vitest'
import { FakeGateway, PASSWORD } from '@/test/fake-gateway'
import { renderApp } from '@/test/render-app'
import { FIRST_ACCOUNT, fill, order, positions, SECOND_ACCOUNT, snapshot } from '@/test/samples'

let gateway: FakeGateway

beforeEach(() => {
  gateway = new FakeGateway().install()
  gateway.accounts = [FIRST_ACCOUNT, SECOND_ACCOUNT]
})

const table = (name: string) => within(screen.getByRole('region', { name }))
const figure = (name: string) => within(screen.getByRole('group', { name }))

async function untilOverviewIsOpen() {
  await screen.findByRole('heading', { name: 'Overview' })
  await waitFor(() => expect(gateway.openStreams).toHaveLength(1))
}

async function openOverview() {
  gateway.isSignedIn = true
  const user = renderApp()
  await untilOverviewIsOpen()
  return user
}

test('signing in opens the first Account', async () => {
  const user = renderApp()

  await user.type(await screen.findByLabelText('Username'), 'justin')
  await user.type(screen.getByLabelText('Password'), PASSWORD)
  await user.click(screen.getByRole('button', { name: 'Sign in' }))

  await untilOverviewIsOpen()
  expect(window.location.hash).toBe(`#/accounts/${FIRST_ACCOUNT.id}/overview`)
  expect(gateway.lastStream.url.searchParams.get('account_id')).toBe(FIRST_ACCOUNT.id)
})

test('a wrong password is refused with a reason', async () => {
  const user = renderApp()

  await user.type(await screen.findByLabelText('Username'), 'justin')
  await user.type(screen.getByLabelText('Password'), 'wrong')
  await user.click(screen.getByRole('button', { name: 'Sign in' }))

  expect(await screen.findByRole('alert')).toHaveTextContent('Wrong username or password')
  // Until the Accounts that the refusal made the page read again are there.
  await new Promise((resolve) => setTimeout(resolve, 50))
  expect(screen.getByLabelText('Username')).toHaveValue('justin')
  expect(screen.getByRole('alert')).toHaveTextContent('Wrong username or password')
})

test('coming back to the tab keeps what was typed into the sign-in form', async () => {
  const user = renderApp()
  await user.type(await screen.findByLabelText('Username'), 'justin')

  window.dispatchEvent(new Event('visibilitychange'))
  await new Promise((resolve) => setTimeout(resolve, 50))

  expect(screen.getByLabelText('Username')).toHaveValue('justin')
})

test('signing out brings back the sign-in form and closes the stream', async () => {
  const user = await openOverview()

  await user.click(screen.getByRole('button', { name: 'Sign out' }))

  expect(await screen.findByLabelText('Username')).toBeVisible()
  expect(gateway.openStreams).toHaveLength(0)
})

test('a failed sign-out says so and stays signed in', async () => {
  const user = await openOverview()
  gateway.isReachable = false

  await user.click(screen.getByRole('button', { name: 'Sign out' }))

  expect(await screen.findByText('Could not sign out. Try again.')).toBeVisible()
  expect(screen.getByRole('heading', { name: 'Overview' })).toBeVisible()
})

test('positions, open Orders, fills and P&L follow the stream', async () => {
  await openOverview()
  gateway.lastStream.send(snapshot([order()]), positions(null))
  expect(table('Open Orders').getByText('ACCEPTED')).toBeVisible()
  expect(table('Positions').getByText('No positions')).toBeVisible()
  expect(table('Recent fills').getByText('No fills')).toBeVisible()

  gateway.lastStream.send(
    { type: 'fill', cursor: '2', fill: fill() },
    { type: 'order', cursor: '3', order: order({ status: 'FILLED' }) },
    positions('0.1', '-9.95'),
  )

  expect(table('Open Orders').getByText('No open Orders')).toBeVisible()
  expect(table('Recent fills').getByText('90,000.5')).toBeVisible()
  expect(table('Positions').getByText('0.1')).toBeVisible()
  expect(figure('P&L today').getByText('-9.95')).toBeVisible()
  expect(screen.getByRole('status')).toHaveTextContent('Live')
})

test('switching Accounts drops the first one’s data and stream', async () => {
  const user = await openOverview()
  const first = gateway.lastStream
  first.send(snapshot([order()], [fill()]), positions('0.1', '5'))

  await user.click(screen.getByRole('combobox', { name: 'Account' }))
  await user.click(await screen.findByRole('option', { name: /Binance testnet/ }))

  await waitFor(() => expect(gateway.openStreams).toHaveLength(1))
  expect(first.isClosed).toBe(true)
  expect(gateway.lastStream.url.searchParams.get('account_id')).toBe(SECOND_ACCOUNT.id)
  expect(screen.queryByText('BTCUSDT')).not.toBeInTheDocument()
  expect(window.location.hash).toBe(`#/accounts/${SECOND_ACCOUNT.id}/overview`)

  first.send({ type: 'fill', cursor: '4', fill: fill() }, positions('9'))
  gateway.lastStream.send(snapshot(), positions(null))

  expect(table('Positions').getByText('No positions')).toBeVisible()
  expect(table('Recent fills').getByText('No fills')).toBeVisible()
})

test('a session that ended elsewhere leads back to the sign-in form', async () => {
  await openOverview()
  gateway.isSignedIn = false

  gateway.lastStream.end()

  expect(await screen.findByLabelText('Username')).toBeVisible()
})

test('data stays on screen, marked as old, while the gateway is away', async () => {
  await openOverview()
  gateway.lastStream.send(snapshot([order()]), positions(null))
  gateway.isReachable = false

  gateway.lastStream.end()

  expect(await screen.findByText('Connection lost')).toBeVisible()
  expect(table('Open Orders').getByText('ACCEPTED')).toBeVisible()
})

test('an Account of someone else opens the User’s first one instead', async () => {
  window.location.hash = '#/accounts/33333333-0000-4000-8000-000000000000/overview'

  await openOverview()

  expect(window.location.hash).toBe(`#/accounts/${FIRST_ACCOUNT.id}/overview`)
})

test('a User without Accounts can still sign out', async () => {
  gateway.accounts = []
  gateway.isSignedIn = true
  renderApp()

  expect(await screen.findByText('No Accounts yet')).toBeVisible()
  expect(screen.getByRole('button', { name: 'Sign out' })).toBeEnabled()
})
