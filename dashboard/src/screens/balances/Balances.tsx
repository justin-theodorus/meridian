import { CircleAlert } from 'lucide-react'
import { useBalances, useCombinedBalances } from '@/api/balances'
import { useAccount } from '@/app/use-account'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { AccountBalancesTable } from '@/screens/balances/AccountBalancesTable'
import { CombinedAssetsTable } from '@/screens/balances/CombinedAssetsTable'
import { CombinedTotal } from '@/screens/balances/CombinedTotal'

export function Balances() {
  const account = useBalances(useAccount().id)
  const combined = useCombinedBalances()
  const error = account.error ?? combined.error
  return (
    <div className="flex flex-col gap-6">
      <h1 className="font-heading text-xl font-semibold">Balances</h1>
      {error && (
        <Alert variant="destructive">
          <CircleAlert />
          <AlertTitle>Balances could not be read</AlertTitle>
          <AlertDescription>
            {error.message}. Balances on this page may be missing or out of date.
          </AlertDescription>
        </Alert>
      )}
      <AccountBalancesTable balances={account.data} hasFailed={account.isError} />
      <CombinedTotal combined={combined.data} hasFailed={combined.isError} />
      <CombinedAssetsTable combined={combined.data} hasFailed={combined.isError} />
    </div>
  )
}
