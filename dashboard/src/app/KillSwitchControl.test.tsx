import { screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import type { KillSwitch } from '@/api/kill-switch'
import { FakeGateway } from '@/test/fake-gateway'
import { renderApp } from '@/test/render-app'
import { FIRST_ACCOUNT, SECOND_ACCOUNT } from '@/test/samples'

const RELEASED: KillSwitch = { is_engaged: false, engaged_at: null }
const ENGAGED: KillSwitch = { is_engaged: true, engaged_at: '2026-12-27T08:00:00Z' }
const GLOBAL = '/v1/kill-switch'
const FIRST = `/v1/accounts/${FIRST_ACCOUNT.id}/kill-switch`
const SECOND = `/v1/accounts/${SECOND_ACCOUNT.id}/kill-switch`

let gateway: FakeGateway
let switches: Map<string, KillSwitch>
let changes: string[]

beforeEach(() => {
  gateway = new FakeGateway().install()
  gateway.accounts = [FIRST_ACCOUNT, SECOND_ACCOUNT]
  gateway.isSignedIn = true
  switches = new Map()
  changes = []
  for (const path of [GLOBAL, FIRST, SECOND]) {
    switches.set(path, RELEASED)
    gateway.answers.set(`GET ${path}`, () => Response.json(switches.get(path)))
    gateway.answers.set(`POST ${path}`, (body) => {
      const { action } = JSON.parse(String(body))
      changes.push(`${action} ${path}`)
      switches.set(path, action === 'engage' ? ENGAGED : RELEASED)
      return Response.json(switches.get(path))
    })
  }
})

afterEach(() => vi.useRealTimers())

const control = () => within(screen.getByRole('group', { name: 'Kill switch' }))
const button = (name: string) => screen.findByRole('button', { name })
const dialog = async () => within(await screen.findByRole('alertdialog'))

test('engaging takes a confirmation', async () => {
  const user = renderApp()
  expect(await screen.findByText('Kill switch: released')).toBeVisible()

  await user.click(await button('Engage Kill switch'))
  expect((await dialog()).getByText(/its open ones are canceled/)).toBeVisible()
  expect(changes).toEqual([])
  await user.click((await dialog()).getByRole('button', { name: 'Engage' }))

  expect(await screen.findByText(/^Kill switch: engaged since 27 Dec 2026/)).toBeVisible()
  expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
  expect(changes).toEqual([`engage ${FIRST}`])
  expect(await button('Release Kill switch')).toHaveFocus()
})

test.each(['Cancel', 'Escape'])('%s leaves the switch alone', async (way) => {
  const user = renderApp()
  await user.click(await button('Engage Kill switch'))

  if (way === 'Escape') {
    await user.keyboard('{Escape}')
  } else {
    await user.click((await dialog()).getByRole('button', { name: 'Cancel' }))
  }

  await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
  expect(changes).toEqual([])
})

test('Enter in the freshly opened dialog does not engage', async () => {
  const user = renderApp()
  await user.click(await button('Engage Kill switch'))
  await dialog()

  await user.keyboard('{Enter}')

  await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
  expect(changes).toEqual([])
})

test('the owner releases an engaged switch', async () => {
  switches.set(FIRST, ENGAGED)
  const user = renderApp()

  await user.click(await button('Release Kill switch'))
  await user.click((await dialog()).getByRole('button', { name: 'Release' }))

  expect(await screen.findByText('Kill switch: released')).toBeVisible()
  expect(changes).toEqual([`release ${FIRST}`])
})

test('each Account shows its own switch', async () => {
  switches.set(SECOND, ENGAGED)
  const user = renderApp()
  expect(await screen.findByText('Kill switch: released')).toBeVisible()

  await user.click(screen.getByRole('combobox', { name: 'Account' }))
  await user.click(await screen.findByRole('option', { name: /Binance testnet/ }))

  expect(await screen.findByText(/^Kill switch: engaged/)).toBeVisible()
})

test('an engaged global switch is shown, and cannot be released here', async () => {
  switches.set(GLOBAL, ENGAGED)
  renderApp()

  expect(await screen.findByText(/^Global Kill switch: engaged/)).toBeVisible()
  expect(await screen.findByText('Kill switch: released')).toBeVisible()
  expect(control().getAllByRole('button')).toHaveLength(1)
  expect(await button('Engage Kill switch')).toBeEnabled()
})

test('a switch set elsewhere shows up, and one that cannot be read says so', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  renderApp()
  expect(await screen.findByText('Kill switch: released')).toBeVisible()

  switches.set(FIRST, ENGAGED)
  await vi.advanceTimersByTimeAsync(5_100)
  expect(await screen.findByText(/^Kill switch: engaged/)).toBeVisible()

  gateway.isReachable = false
  await vi.advanceTimersByTimeAsync(5_100)
  expect(await screen.findByText(/^Kill switch: engaged.*may be out of date/)).toBeVisible()
})

test('an open dialog stays and keeps its question when the switch is set elsewhere', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const user = renderApp()
  await user.click(await button('Engage Kill switch'))

  switches.set(FIRST, ENGAGED)
  await vi.advanceTimersByTimeAsync(5_100)

  expect(await screen.findByText(/^Kill switch: engaged/)).toBeInTheDocument()
  expect((await dialog()).getByText('Engage the Kill switch?')).toBeVisible()
  await user.click((await dialog()).getByRole('button', { name: 'Engage' }))
  await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
  expect(changes).toEqual([`engage ${FIRST}`])
})

test('a global switch that has not been read yet is not taken for released', async () => {
  const answer = fetch
  vi.stubGlobal('fetch', (path: string, init?: RequestInit) =>
    path === GLOBAL ? new Promise(() => {}) : answer(path, init),
  )
  renderApp()

  expect(await screen.findByText('Kill switch: released')).toBeVisible()
  expect(screen.getByText('Global Kill switch: unknown')).toBeVisible()
})

test('an unknown state can still be engaged', async () => {
  gateway.answers.delete(`GET ${FIRST}`)
  const user = renderApp()
  expect(await screen.findByText('Kill switch: unknown')).toBeVisible()

  await user.click(await button('Engage Kill switch'))
  await user.click((await dialog()).getByRole('button', { name: 'Engage' }))

  expect(await screen.findByText(/^Kill switch: engaged/)).toBeVisible()
})

test('a failure is shown in the dialog, which can be used to try again', async () => {
  const user = renderApp()
  await user.click(await button('Engage Kill switch'))
  gateway.isReachable = false
  await user.click((await dialog()).getByRole('button', { name: 'Engage' }))
  expect(await (await dialog()).findByRole('alert')).toHaveTextContent('did not confirm it')

  gateway.isReachable = true
  await user.click((await dialog()).getByRole('button', { name: 'Engage' }))

  expect(await screen.findByText(/^Kill switch: engaged/)).toBeVisible()
  expect(changes).toEqual([`engage ${FIRST}`])
})
