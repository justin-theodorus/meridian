import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { openAccountStream } from '@/api/account-stream'
import { FakeGateway } from '@/test/fake-gateway'
import { order, positions, snapshot } from '@/test/samples'

const handlers = { onMessage: vi.fn(), onDisconnect: vi.fn(), onUnreadable: vi.fn() }
let gateway: FakeGateway

beforeEach(() => {
  vi.useFakeTimers()
  vi.clearAllMocks()
  gateway = new FakeGateway().install()
})

afterEach(() => vi.useRealTimers())

test('opens the stream of one Account on the page’s own origin', () => {
  openAccountStream('account-1', handlers)

  expect(gateway.lastStream.url.href).toBe('ws://localhost:3000/v1/stream?account_id=account-1')
})

test('resumes after the last cursor when the stream ends', () => {
  openAccountStream('account-1', handlers)
  gateway.lastStream.send(snapshot([], [], '7'), positions(null))
  gateway.lastStream.send({ type: 'order', cursor: '9', order: order() }, positions(null))

  gateway.lastStream.end()
  vi.advanceTimersByTime(1_000)

  expect(handlers.onDisconnect).toHaveBeenCalledOnce()
  expect(gateway.streams).toHaveLength(2)
  expect(gateway.lastStream.url.searchParams.get('after')).toBe('9')
})

test('waits longer after each failure, and starts over once a message arrives', () => {
  openAccountStream('account-1', handlers)
  gateway.lastStream.end()
  vi.advanceTimersByTime(1_000)
  gateway.lastStream.end()
  vi.advanceTimersByTime(1_999)
  expect(gateway.streams).toHaveLength(2)
  vi.advanceTimersByTime(1)
  expect(gateway.streams).toHaveLength(3)

  gateway.lastStream.send(positions(null))
  gateway.lastStream.end()
  vi.advanceTimersByTime(1_000)

  expect(gateway.streams).toHaveLength(4)
})

test('never waits longer than half a minute', () => {
  openAccountStream('account-1', handlers)
  for (let failure = 0; failure < 20; failure += 1) {
    gateway.lastStream.end()
    vi.advanceTimersByTime(30_000)
  }

  expect(gateway.streams).toHaveLength(21)
})

test('stays closed and silent once it is closed', () => {
  const close = openAccountStream('account-1', handlers)
  const stream = gateway.lastStream
  close()

  stream.send(snapshot())
  stream.end()
  vi.advanceTimersByTime(60_000)

  expect(gateway.streams).toHaveLength(1)
  expect(handlers.onMessage).not.toHaveBeenCalled()
})

test('does not reconnect if it is closed while waiting to', () => {
  const close = openAccountStream('account-1', handlers)
  gateway.lastStream.end()
  close()
  vi.advanceTimersByTime(60_000)

  expect(gateway.streams).toHaveLength(1)
})

test.each(['not JSON', '{"type":"unknown"}', '{"type":"positions","daily_pnl":1}'])(
  'stops at a message it cannot read: %s',
  (message) => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined)
    openAccountStream('account-1', handlers)

    gateway.lastStream.send(message)
    vi.advanceTimersByTime(60_000)

    expect(handlers.onUnreadable).toHaveBeenCalledOnce()
    expect(gateway.openStreams).toHaveLength(0)
    expect(gateway.streams).toHaveLength(1)
  },
)
