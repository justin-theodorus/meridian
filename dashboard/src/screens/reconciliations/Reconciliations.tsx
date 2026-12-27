import { CircleAlert, Scale } from 'lucide-react'
import { useEffect, useEffectEvent } from 'react'
import { useNavigate, useParams } from 'react-router'
import { GatewayError } from '@/api/client'
import { useLatestRun, useReconciliation, useRunReconciliation } from '@/api/reconciliations'
import { useAccount } from '@/app/use-account'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@/components/ui/empty'
import { Skeleton } from '@/components/ui/skeleton'
import { Differences, Result } from '@/screens/reconciliations/Report'
import { RunCard } from '@/screens/reconciliations/RunCard'

export function Reconciliations() {
  const { id, venue } = useAccount()
  return (
    <div className="flex flex-col gap-6">
      <h1 className="font-heading text-xl font-semibold">Reconciliations</h1>
      {venue === 'simulator' ? <NothingToReconcile /> : <Viewer accountId={id} />}
    </div>
  )
}

function NothingToReconcile() {
  return (
    <Empty>
      <EmptyHeader>
        <EmptyMedia variant="icon">
          <Scale />
        </EmptyMedia>
        <EmptyTitle>Nothing to reconcile</EmptyTitle>
        <EmptyDescription>
          This Account trades on the Simulator. Only an Account on an external Venue has records to
          compare the Ledger with.
        </EmptyDescription>
      </EmptyHeader>
    </Empty>
  )
}

/** The report whose ID is in the path or, without one, the latest run. */
function Viewer({ accountId }: { accountId: string }) {
  const path = `/accounts/${accountId}/reconciliations`
  const idInPath = useParams()['*'] || undefined
  const navigate = useNavigate()
  const { mutate } = useRunReconciliation(accountId)
  const latestRun = useLatestRun(accountId)
  const isRunning = latestRun?.status === 'pending'
  const latestId = latestRun?.report?.id
  const report = useReconciliation(accountId, idInPath ?? latestId)

  const linkToLatest = useEffectEvent((reportId: string) => {
    if (!idInPath) {
      void navigate(`${path}/${reportId}`, { replace: true })
    }
  })
  // Not a callback of `mutate`, which is lost if the screen was left during the run.
  // It waits for a new report, because `run` clears the path before the last one is gone.
  useEffect(() => {
    if (latestId) {
      linkToLatest(latestId)
    }
  }, [latestId])

  function run(csv: File | null) {
    void navigate(path)
    mutate(csv)
  }

  return (
    <>
      <RunCard isRunning={isRunning} onRun={run} />
      {!idInPath && latestRun?.error && (
        <Failure title="The Reconciliation did not finish" error={latestRun.error} />
      )}
      {report.error && <Failure title="The report could not be read" error={report.error} />}
      {report.isLoading && <Skeleton className="h-24 w-full" />}
      {/* Always there, because a screen reader may miss one that arrives with its content. */}
      <div role="status" className="empty:-mt-6">
        {report.data && <Result report={report.data} />}
      </div>
      {report.data && !report.data.is_clean && <Differences of={report.data.differences} />}
    </>
  )
}

function Failure({ title, error }: { title: string; error: Error }) {
  const reasons = error instanceof GatewayError ? error.reasons : [NO_ANSWER]
  return (
    <Alert variant="destructive">
      <CircleAlert />
      <AlertTitle>{title}</AlertTitle>
      <AlertDescription>
        {reasons.length === 1 ? (
          reasons[0]
        ) : (
          <ul className="list-disc pl-4">
            {reasons.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        )}
      </AlertDescription>
    </Alert>
  )
}

const NO_ANSWER =
  'No usable answer came from the gateway. Try again: a Reconciliation only compares and changes no balance.'
