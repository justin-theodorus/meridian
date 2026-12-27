import type {
  Fill,
  Order,
  OrderStatus,
  PositionsMessage,
  StreamMessage,
} from '@/api/account-stream'

/** As many as the gateway sends in a snapshot. */
export const RECENT_FILLS = 100

const FINAL_STATUSES: ReadonlySet<OrderStatus> = new Set<OrderStatus>([
  'FILLED',
  'CANCELED',
  'EXPIRED',
  'REJECTED',
])

export type Connection = 'connecting' | 'live' | 'reconnecting' | 'unreadable'

export interface LiveAccount {
  connection: Connection
  /** Oldest first. */
  openOrders: readonly Order[]
  /** Oldest first. */
  fills: readonly Fill[]
  /** Null until the first ones arrive, which is after the snapshot. */
  positions: PositionsMessage | null
}

export type LiveAccountAction = StreamMessage | { type: 'disconnected' } | { type: 'unreadable' }

export const INITIAL_LIVE_ACCOUNT: LiveAccount = {
  connection: 'connecting',
  openOrders: [],
  fills: [],
  positions: null,
}

export function updateLiveAccount(state: LiveAccount, action: LiveAccountAction): LiveAccount {
  switch (action.type) {
    case 'disconnected':
      return { ...state, connection: 'reconnecting' }
    case 'unreadable':
      return { ...state, connection: 'unreadable' }
    case 'snapshot':
      return {
        ...state,
        connection: 'live',
        openOrders: action.orders,
        fills: action.fills,
      }
    case 'order':
      return {
        ...state,
        connection: 'live',
        openOrders: withOrder(state.openOrders, action.order),
      }
    case 'fill':
      return {
        ...state,
        connection: 'live',
        fills: [...state.fills, action.fill].slice(-RECENT_FILLS),
      }
    case 'positions':
      return { ...state, connection: 'live', positions: action }
  }
}

function withOrder(orders: readonly Order[], changed: Order): readonly Order[] {
  if (FINAL_STATUSES.has(changed.status)) {
    return orders.filter((order) => order.id !== changed.id)
  }
  return orders.some((order) => order.id === changed.id)
    ? orders.map((order) => (order.id === changed.id ? changed : order))
    : [...orders, changed]
}
