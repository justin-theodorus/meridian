import { CircleCheck, TriangleAlert } from 'lucide-react'
import type { Reconciliation } from '@/api/reconciliations'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { formatMoment } from '@/lib/format'
import {
  BalanceDifferences,
  FillDifferences,
  PositionDifferences,
} from '@/screens/reconciliations/differences'

const SOURCES: Record<Reconciliation['source'], string> = {
  venue_api: 'the Venue’s API',
  csv: 'an uploaded CSV',
}

export function Report({ report }: { report: Reconciliation }) {
  const { balances, fills, positions } = report.differences
  return (
    <>
      {report.is_clean ? (
        <Alert role="status">
          <CircleCheck className="text-emerald-700 dark:text-emerald-400" />
          <AlertTitle>Clean: no differences</AlertTitle>
          <Scope report={report} />
        </Alert>
      ) : (
        <Alert role="status">
          <TriangleAlert className="text-destructive" />
          <AlertTitle className="text-destructive">
            {count(balances.length + fills.length + positions.length, 'difference')}
          </AlertTitle>
          <Scope report={report} />
        </Alert>
      )}
      {!report.is_clean && (
        <>
          <BalanceDifferences rows={balances} />
          <FillDifferences rows={fills} />
          <PositionDifferences rows={positions} />
        </>
      )}
    </>
  )
}

/** What was compared, so that a clean report says how much it covers. */
function Scope({ report }: { report: Reconciliation }) {
  return (
    <AlertDescription>
      <p>
        Compared with {SOURCES[report.source]} on {formatMoment(report.created_at)}, for the time
        since {formatMoment(report.period_started_at)}.
      </p>
      <p>
        {report.matched_fills === 1 ? '1 fill matches' : `${report.matched_fills} fills match`}.
        {report.earlier_fills > 0 &&
          ` ${count(report.earlier_fills, 'earlier fill')} left out, because the Venue grant already includes ${report.earlier_fills === 1 ? 'it' : 'them'}.`}
      </p>
    </AlertDescription>
  )
}

const count = (amount: number, noun: string) => `${amount} ${noun}${amount === 1 ? '' : 's'}`
