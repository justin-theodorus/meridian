import { expect, test } from 'vitest'
import {
  INITIAL_LIVE_ACCOUNT,
  type LiveAccountAction,
  RECENT_FILLS,
  updateLiveAccount,
} from '@/screens/overview/live-account'
import { fill, order, positions, snapshot } from '@/test/samples'

function after(...actions: LiveAccountAction[]) {
  return actions.reduce(updateLiveAccount, INITIAL_LIVE_ACCOUNT)
}

test('a new Order joins the open ones and a changed one is replaced', () => {
  const state = after(
    snapshot([order({ id: 'a' })]),
    { type: 'order', cursor: '2', order: order({ id: 'b' }) },
    { type: 'order', cursor: '3', order: order({ id: 'a', status: 'PARTIALLY_FILLED' }) },
  )

  expect(state.openOrders.map(({ id, status }) => [id, status])).toEqual([
    ['a', 'PARTIALLY_FILLED'],
    ['b', 'ACCEPTED'],
  ])
})

test.each(['FILLED', 'CANCELED', 'EXPIRED', 'REJECTED'] as const)(
  'a %s Order is no longer open',
  (status) => {
    const state = after(snapshot([order()]), {
      type: 'order',
      cursor: '2',
      order: order({ status }),
    })

    expect(state.openOrders).toEqual([])
  },
)

test('only the most recent fills are kept', () => {
  const state = after(
    snapshot(
      [],
      Array.from({ length: RECENT_FILLS }, (_, id) => fill({ venue_fill_id: `${id}` })),
    ),
    { type: 'fill', cursor: '2', fill: fill({ venue_fill_id: 'new' }) },
  )

  expect(state.fills).toHaveLength(RECENT_FILLS)
  expect(state.fills[0]?.venue_fill_id).toBe('1')
  expect(state.fills.at(-1)?.venue_fill_id).toBe('new')
})

test('a snapshot replaces the Orders and fills that were there', () => {
  const state = after(snapshot([order()], [fill()]), snapshot())

  expect(state).toMatchObject({ openOrders: [], fills: [] })
})

test('what was known stays while the stream reconnects', () => {
  const state = after(snapshot([order()]), positions('0.1'), { type: 'disconnected' })

  expect(state.connection).toBe('reconnecting')
  expect(state.openOrders).toHaveLength(1)
  expect(updateLiveAccount(state, positions('0.1')).connection).toBe('live')
})
