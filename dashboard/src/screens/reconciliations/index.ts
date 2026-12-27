import { Scale } from 'lucide-react'
import type { Screen } from '@/app/screens'
import { Reconciliations } from '@/screens/reconciliations/Reconciliations'

export const screen: Screen = {
  title: 'Reconciliations',
  icon: Scale,
  order: 40,
  Component: Reconciliations,
}
