import { z } from 'zod'

const FIRST_RETRY_MS = 1_000
const LAST_RETRY_MS = 30_000

const orderStatus = z.enum([
  'PENDING_SEND',
  'ACCEPTED',
  'PARTIALLY_FILLED',
  'PENDING_CANCEL',
  'FILLED',
  'CANCELED',
  'EXPIRED',
  'REJECTED',
])

const order = z.object({
  id: z.string(),
  symbol: z.string(),
  side: z.enum(['BUY', 'SELL']),
  type: z.string(),
  time_in_force: z.string(),
  price: z.string().nullable(),
  quantity: z.string(),
  filled_quantity: z.string(),
  status: orderStatus,
  created_at: z.string(),
})

const fill = z.object({
  venue_fill_id: z.string(),
  order_id: z.string(),
  symbol: z.string(),
  side: z.enum(['BUY', 'SELL']),
  price: z.string(),
  quantity: z.string(),
  fee: z.string(),
  fee_asset: z.string(),
  filled_at: z.string(),
})

const position = z.object({
  symbol: z.string(),
  quantity: z.string(),
  average_cost: z.string().nullable(),
  open_buy_quantity: z.string(),
  open_sell_quantity: z.string(),
  valuation_price: z.string().nullable(),
  realized_pnl_today: z.string(),
  unrealized_pnl: z.string(),
})

const streamMessage = z.discriminatedUnion('type', [
  z.object({
    type: z.literal('snapshot'),
    cursor: z.string(),
    orders: z.array(order),
    fills: z.array(fill),
  }),
  z.object({ type: z.literal('order'), cursor: z.string(), order }),
  z.object({ type: z.literal('fill'), cursor: z.string(), fill }),
  z.object({
    type: z.literal('positions'),
    positions: z.array(position),
    realized_pnl_today: z.string(),
    unrealized_pnl: z.string(),
    daily_pnl: z.string(),
  }),
])

export type OrderStatus = z.infer<typeof orderStatus>
export type Order = z.infer<typeof order>
export type Fill = z.infer<typeof fill>
export type Position = z.infer<typeof position>
export type StreamMessage = z.infer<typeof streamMessage>
export type PositionsMessage = Extract<StreamMessage, { type: 'positions' }>

export interface StreamHandlers {
  onMessage: (message: StreamMessage) => void
  /** The stream ended or was refused, and will be opened again. The browser does not say why. */
  onDisconnect: () => void
  /** The gateway sent something this version of the page cannot read. The stream stays closed. */
  onUnreadable: () => void
}

/**
 * Follow `WS /v1/stream` for one Account until the returned function is called.
 *
 * It reconnects after the last cursor, so that nothing is missed or repeated (ADR 0012).
 */
export function openAccountStream(accountId: string, handlers: StreamHandlers): () => void {
  let cursor: string | null = null
  let failures = 0
  let retry: ReturnType<typeof setTimeout> | undefined
  let socket: WebSocket

  function connect() {
    socket = new WebSocket(streamUrl(accountId, cursor))
    socket.onmessage = (event: MessageEvent<string>) => {
      const message = readMessage(event.data)
      if (message === null) {
        close()
        handlers.onUnreadable()
        return
      }
      failures = 0
      if ('cursor' in message) {
        cursor = message.cursor
      }
      handlers.onMessage(message)
    }
    socket.onclose = () => {
      retry = setTimeout(connect, Math.min(FIRST_RETRY_MS * 2 ** failures, LAST_RETRY_MS))
      failures += 1
      handlers.onDisconnect()
    }
  }

  function close() {
    clearTimeout(retry)
    socket.onmessage = null
    socket.onclose = null
    socket.close()
  }

  connect()
  return close
}

function readMessage(data: string): StreamMessage | null {
  try {
    return streamMessage.parse(JSON.parse(data))
  } catch (error) {
    console.error('Unreadable message on the Account stream', error)
    return null
  }
}

function streamUrl(accountId: string, after: string | null): URL {
  const url = new URL('/v1/stream', window.location.href)
  url.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  url.searchParams.set('account_id', accountId)
  if (after !== null) {
    url.searchParams.set('after', after)
  }
  return url
}
