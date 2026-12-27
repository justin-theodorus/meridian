import { useQuery } from '@tanstack/react-query'
import { z } from 'zod'
import { request } from '@/api/client'

const REFRESH_MS = 10_000

const assetBalance = z.object({
  asset: z.string(),
  holding: z.string(),
  fees: z.string(),
  realized_pnl: z.string(),
})

const combinedAsset = z.object({
  asset: z.string(),
  holding: z.string(),
  assumed_equal_to: z.string().nullable(),
  rate: z.string().nullable(),
  value: z.string().nullable(),
})

const combinedBalances = z.object({
  base_currency: z.string(),
  total: z.string().nullable(),
  rate_date: z.string().nullable(),
  are_rates_old: z.boolean(),
  assets: z.array(combinedAsset),
})

export type AssetBalance = z.infer<typeof assetBalance>
export type CombinedAsset = z.infer<typeof combinedAsset>
export type CombinedBalances = z.infer<typeof combinedBalances>

/** What one Account holds per Asset. */
export function useBalances(accountId: string) {
  return useQuery({
    queryKey: ['balances', accountId],
    queryFn: () => request(`/v1/accounts/${accountId}/balances`, z.array(assetBalance)),
    refetchInterval: REFRESH_MS,
  })
}

/** What the User holds over all their Accounts, converted to SGD by the gateway. */
export function useCombinedBalances() {
  return useQuery({
    queryKey: ['combined-balances'],
    queryFn: () => request('/v1/combined-balances', combinedBalances),
    refetchInterval: REFRESH_MS,
  })
}
