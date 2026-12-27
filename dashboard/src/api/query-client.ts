import { MutationCache, QueryCache, QueryClient } from '@tanstack/react-query'
import { ACCOUNTS_KEY } from '@/api/accounts'
import { GatewayError, isSignedOut } from '@/api/client'

const MAX_RETRIES = 2

/** Any 401 rereads the Accounts, which brings back the sign-in form if the session has ended. */
export function createQueryClient(): QueryClient {
  const onError = (error: Error) => {
    if (isSignedOut(error)) {
      void client.invalidateQueries({ queryKey: ACCOUNTS_KEY })
    }
  }
  const client = new QueryClient({
    queryCache: new QueryCache({ onError }),
    mutationCache: new MutationCache({ onError }),
    defaultOptions: {
      // The gateway may run on this machine, which needs no network.
      queries: { networkMode: 'always', retry: shouldRetry },
      mutations: { networkMode: 'always' },
    },
  })
  return client
}

function shouldRetry(failureCount: number, error: Error): boolean {
  const isRefusal = error instanceof GatewayError && error.status < 500
  return !isRefusal && failureCount < MAX_RETRIES
}
