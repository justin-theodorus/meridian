import { ChartCandlestick } from 'lucide-react'
import type { Screen } from '@/app/screens'
import { Overview } from '@/screens/overview/Overview'

export const screen: Screen = {
  title: 'Overview',
  icon: ChartCandlestick,
  order: 10,
  Component: Overview,
}
