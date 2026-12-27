import { Fragment } from 'react'
import { Navigate, Outlet, useParams } from 'react-router'
import { useAccounts } from '@/api/accounts'
import { AccountControls } from '@/app/AccountControls'
import { AppHeader } from '@/app/AppHeader'

export function AccountLayout() {
  const { accountId } = useParams()
  const account = useAccounts().data?.find((each) => each.id === accountId)
  if (!account) {
    return <Navigate to="/" replace />
  }
  return (
    <div className="flex min-h-svh flex-col">
      <AppHeader>
        <AccountControls key={account.id} account={account} />
      </AppHeader>
      <main className="mx-auto w-full max-w-7xl flex-1 p-4 md:p-6">
        {/* The key keeps one Account's data off another's screen. */}
        <Fragment key={account.id}>
          <Outlet context={account} />
        </Fragment>
      </main>
    </div>
  )
}
