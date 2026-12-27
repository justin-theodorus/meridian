import { CalendarClock, CircleAlert } from 'lucide-react'
import type { CombinedAsset, CombinedBalances } from '@/api/balances'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'
import { formatCalendarDate, formatMoney } from '@/lib/format'

const TITLE = 'All Accounts in SGD'
/** A testnet Account can hold hundreds of coins. */
const MAX_NAMES = 5

interface CombinedTotalProps {
  /** Undefined until it is read. */
  combined: CombinedBalances | undefined
  hasFailed: boolean
}

export function CombinedTotal({ combined, hasFailed }: CombinedTotalProps) {
  const rateDate = combined?.rate_date ?? null
  const leftOut = combined?.assets.filter((asset) => asset.value === null) ?? []
  return (
    <div className="flex flex-col gap-4">
      {combined && rateDate === null && (
        <Alert>
          <CircleAlert />
          <AlertTitle>No exchange rates</AlertTitle>
          <AlertDescription>
            The ECB’s rates could not be fetched, so nothing is converted to SGD. The gateway keeps
            trying.
          </AlertDescription>
        </Alert>
      )}
      {combined?.are_rates_old && rateDate !== null && (
        <Alert>
          <CalendarClock />
          <AlertTitle>Old exchange rates</AlertTitle>
          <AlertDescription>
            The latest rates the gateway could get are from {formatCalendarDate(rateDate)}. The ECB
            should have published newer ones by now.
          </AlertDescription>
        </Alert>
      )}
      <Card role="group" aria-label={TITLE}>
        <CardHeader>
          <CardTitle>{TITLE}</CardTitle>
          <CardDescription>
            {rateDate !== null && <>ECB reference rates of {formatCalendarDate(rateDate)}. </>}
            USDT is assumed to be worth 1.00 USD. For display only: the Ledger keeps every Asset as
            it is.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-1">
          <span className="text-2xl font-semibold tabular-nums">
            <Total combined={combined} hasFailed={hasFailed} />
          </span>
          {rateDate !== null && leftOut.length > 0 && (
            <span className="text-muted-foreground">
              Not in the total, because the ECB has no rate: {names(leftOut)}
            </span>
          )}
        </CardContent>
      </Card>
    </div>
  )
}

function Total({ combined, hasFailed }: CombinedTotalProps) {
  if (!combined) {
    return hasFailed ? 'Not available' : <Skeleton className="h-8 w-32" />
  }
  return combined.total === null ? 'Not available' : `${formatMoney(combined.total)} SGD`
}

function names(assets: readonly CombinedAsset[]): string {
  const shown = assets.slice(0, MAX_NAMES).map((each) => each.asset)
  const more = assets.length - shown.length
  return more > 0 ? `${shown.join(', ')} and ${more} more` : shown.join(', ')
}
