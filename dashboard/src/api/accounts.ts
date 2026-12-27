import { useQuery } from '@tanstack/react-query'
import { z } from 'zod'
import { request } from '@/api/client'

export const ACCOUNTS_KEY = ['accounts'] as const

const account = z.object({
  id: z.string(),
  venue: z.enum(['simulator', 'binance_testnet']),
  created_at: z.string(),
})

export type Account = z.infer<typeof account>

/** The User's Accounts, oldest first. Its 401 is how the page knows that no one is signed in. */
export function useAccounts() {
  return useQuery({
    queryKey: ACCOUNTS_KEY,
    queryFn: () => request('/v1/accounts', z.array(account)),
  })
}
