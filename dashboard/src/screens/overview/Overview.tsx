import { CircleAlert, WifiOff } from 'lucide-react'
import { useAccount } from '@/app/use-account'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { FillsTable } from '@/screens/overview/FillsTable'
import type { Connection } from '@/screens/overview/live-account'
import { OpenOrdersTable } from '@/screens/overview/OpenOrdersTable'
import { PnlCards } from '@/screens/overview/PnlCards'
import { PositionsTable } from '@/screens/overview/PositionsTable'
import { useLiveAccount } from '@/screens/overview/use-live-account'

const CONNECTION_LABELS: Record<Connection, string> = {
  connecting: 'Connecting',
  live: 'Live',
  reconnecting: 'Reconnecting',
  unreadable: 'Stopped',
}

export function Overview() {
  const { connection, positions, openOrders, fills } = useLiveAccount(useAccount().id)
  // The positions come last, so everything else is there by then.
  const isLoading = positions === null
  return (
    <div className="flex flex-col gap-6">
      <div className="flex items-center gap-3">
        <h1 className="font-heading text-xl font-semibold">Overview</h1>
        <Badge variant={connection === 'live' ? 'secondary' : 'outline'} role="status">
          {CONNECTION_LABELS[connection]}
        </Badge>
      </div>
      {connection === 'reconnecting' && (
        <Alert>
          <WifiOff />
          <AlertTitle>Connection lost</AlertTitle>
          <AlertDescription>
            Trying again. What you see may be out of date until then.
          </AlertDescription>
        </Alert>
      )}
      {connection === 'unreadable' && (
        <Alert variant="destructive">
          <CircleAlert />
          <AlertTitle>Updates have stopped</AlertTitle>
          <AlertDescription>
            The gateway sent something this page cannot read. Reload the page.
          </AlertDescription>
        </Alert>
      )}
      <PnlCards totals={positions} />
      <PositionsTable positions={positions?.positions ?? []} isLoading={isLoading} />
      <OpenOrdersTable orders={openOrders} isLoading={isLoading} />
      <FillsTable fills={fills} isLoading={isLoading} />
    </div>
  )
}
