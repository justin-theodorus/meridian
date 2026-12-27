import { useQuery } from '@tanstack/react-query'
import { z } from 'zod'
import { isSignedOut, request } from '@/api/client'

export const ACCOUNTS_KEY = ['accounts'] as const

const account = z.object({
  id: z.string(),
  venue: z.enum(['simulator', 'binance_testnet']),
  created_at: z.string(),
})

export type Account = z.infer<typeof account>

/**
 * The User's Accounts, oldest first, or null while no one is signed in.
 *
 * Null is data and not an error, so that the sign-in form stays while they are read again.
 */
export function useAccounts() {
  return useQuery({
    queryKey: ACCOUNTS_KEY,
    queryFn: readAccounts,
  })
}

async function readAccounts(): Promise<Account[] | null> {
  try {
    return await request('/v1/accounts', z.array(account))
  } catch (error) {
    if (isSignedOut(error)) {
      return null
    }
    throw error
  }
}
