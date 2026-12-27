import { Coins } from 'lucide-react'
import type { Screen } from '@/app/screens'
import { Balances } from '@/screens/balances/Balances'

export const screen: Screen = {
  title: 'Balances',
  icon: Coins,
  order: 20,
  Component: Balances,
}
