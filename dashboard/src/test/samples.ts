import type { Account } from '@/api/accounts'
import type { Fill, Order, PositionsMessage, StreamMessage } from '@/api/account-stream'

export const FIRST_ACCOUNT: Account = {
  id: '11111111-0000-4000-8000-000000000000',
  venue: 'simulator',
  created_at: '2026-12-01T00:00:00Z',
}

export const SECOND_ACCOUNT: Account = {
  id: '22222222-0000-4000-8000-000000000000',
  venue: 'binance_testnet',
  created_at: '2026-12-02T00:00:00Z',
}

export function order(changes: Partial<Order> = {}): Order {
  return {
    id: 'order-1',
    symbol: 'BTCUSDT',
    side: 'BUY',
    type: 'LIMIT',
    time_in_force: 'GTC',
    price: '90000.5',
    quantity: '0.1',
    filled_quantity: '0',
    status: 'ACCEPTED',
    created_at: '2026-12-27T08:00:00Z',
    ...changes,
  }
}

export function fill(changes: Partial<Fill> = {}): Fill {
  return {
    venue_fill_id: 'fill-1',
    order_id: 'order-1',
    symbol: 'BTCUSDT',
    side: 'BUY',
    price: '90000.5',
    quantity: '0.1',
    fee: '0',
    fee_asset: 'USDT',
    filled_at: '2026-12-27T08:00:01Z',
    ...changes,
  }
}

export function snapshot(orders: Order[] = [], fills: Fill[] = [], cursor = '1'): StreamMessage {
  return { type: 'snapshot', cursor, orders, fills }
}

export function positions(quantity: string | null, dailyPnl = '0'): PositionsMessage {
  return {
    type: 'positions',
    positions:
      quantity === null
        ? []
        : [
            {
              symbol: 'BTCUSDT',
              quantity,
              average_cost: '90000.5',
              open_buy_quantity: '0',
              open_sell_quantity: '0',
              valuation_price: '90100',
              realized_pnl_today: '0',
              unrealized_pnl: dailyPnl,
            },
          ],
    realized_pnl_today: '0',
    unrealized_pnl: dailyPnl,
    daily_pnl: dailyPnl,
  }
}
