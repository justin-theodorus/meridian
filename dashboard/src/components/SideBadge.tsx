import { ArrowDownRight, ArrowUpRight } from 'lucide-react'
import { Badge } from '@/components/ui/badge'

export function SideBadge({ side }: { side: 'BUY' | 'SELL' }) {
  const Icon = side === 'BUY' ? ArrowUpRight : ArrowDownRight
  return (
    <Badge variant="outline">
      <Icon data-icon="inline-start" />
      {side === 'BUY' ? 'Buy' : 'Sell'}
    </Badge>
  )
}
