import { type QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { CircleAlert } from 'lucide-react'
import type { ComponentProps } from 'react'
import { RouterProvider } from 'react-router/dom'
import { useAccounts } from '@/api/accounts'
import { isSignedOut } from '@/api/client'
import { SignIn } from '@/app/SignIn'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Spinner } from '@/components/ui/spinner'

interface AppProps {
  queryClient: QueryClient
  router: ComponentProps<typeof RouterProvider>['router']
}

export function App({ queryClient, router }: AppProps) {
  return (
    <QueryClientProvider client={queryClient}>
      <SessionGate router={router} />
    </QueryClientProvider>
  )
}

function SessionGate({ router }: Pick<AppProps, 'router'>) {
  const accounts = useAccounts()
  if (isSignedOut(accounts.error)) {
    return <SignIn />
  }
  // An error next to data is a failed refresh, and what is on screen says for itself how old it is.
  if (accounts.data) {
    return <RouterProvider router={router} />
  }
  return (
    <main className="flex min-h-svh items-center justify-center p-6">
      {accounts.isPending ? (
        <Spinner className="size-6" />
      ) : (
        <div className="flex w-full max-w-sm flex-col gap-4">
          <Alert variant="destructive">
            <CircleAlert />
            <AlertTitle>Could not reach the gateway</AlertTitle>
            <AlertDescription>Check that it is running, then try again.</AlertDescription>
          </Alert>
          <Button onClick={() => void accounts.refetch()}>Try again</Button>
        </div>
      )}
    </main>
  )
}
