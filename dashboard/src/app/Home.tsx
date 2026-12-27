import { Wallet } from 'lucide-react'
import { Navigate } from 'react-router'
import { useAccounts } from '@/api/accounts'
import { AppHeader } from '@/app/AppHeader'
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@/components/ui/empty'

export function Home() {
  const accounts = useAccounts().data ?? []
  if (accounts[0]) {
    return <Navigate to={`/accounts/${accounts[0].id}`} replace />
  }
  return (
    <div className="flex min-h-svh flex-col">
      <AppHeader />
      <Empty>
        <EmptyHeader>
          <EmptyMedia variant="icon">
            <Wallet />
          </EmptyMedia>
          <EmptyTitle>No Accounts yet</EmptyTitle>
          <EmptyDescription>
            Create one with POST /v1/accounts, then reload this page.
          </EmptyDescription>
        </EmptyHeader>
      </Empty>
    </div>
  )
}
