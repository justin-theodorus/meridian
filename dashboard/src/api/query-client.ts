import { MutationCache, QueryCache, QueryClient } from '@tanstack/react-query'
import { ACCOUNTS_KEY } from '@/api/accounts'
import { GatewayError, isSignedOut } from '@/api/client'

const MAX_RETRIES = 2

/** Any 401 rereads the Accounts, whose own 401 brings back the sign-in form. */
export function createQueryClient(): QueryClient {
  const rereadAccounts = () => client.invalidateQueries({ queryKey: ACCOUNTS_KEY })
  const client = new QueryClient({
    queryCache: new QueryCache({
      onError: (error, query) => {
        if (isSignedOut(error) && query.queryKey[0] !== ACCOUNTS_KEY[0]) {
          void rereadAccounts()
        }
      },
    }),
    mutationCache: new MutationCache({
      onError: (error) => {
        if (isSignedOut(error)) {
          void rereadAccounts()
        }
      },
    }),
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
