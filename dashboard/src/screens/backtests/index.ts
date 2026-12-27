import { FlaskConical } from 'lucide-react'
import type { Screen } from '@/app/screens'
import { Backtests } from '@/screens/backtests/Backtests'

export const screen: Screen = {
  title: 'Backtests',
  icon: FlaskConical,
  order: 40,
  Component: Backtests,
}
