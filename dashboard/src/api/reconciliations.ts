import { useMutation, useMutationState, useQuery, useQueryClient } from '@tanstack/react-query'
import { z } from 'zod'
import { request } from '@/api/client'

const changes = z.record(z.string(), z.string())

const balanceDifference = z.object({ asset: z.string(), venue: z.string(), ledger: z.string() })

const fillDifference = z.object({
  venue_fill_id: z.string(),
  filled_at: z.string(),
  venue: changes.nullable(),
  ledger: changes.nullable(),
})

const positionDifference = z.object({
  symbol: z.string(),
  gateway: z.string(),
  ledger: z.string(),
})

const reconciliation = z.object({
  id: z.string(),
  source: z.enum(['venue_api', 'csv']),
  period_started_at: z.string(),
  created_at: z.string(),
  is_clean: z.boolean(),
  matched_fills: z.number(),
  earlier_fills: z.number(),
  differences: z.object({
    balances: z.array(balanceDifference),
    fills: z.array(fillDifference),
    positions: z.array(positionDifference),
  }),
})

export type BalanceDifference = z.infer<typeof balanceDifference>
export type FillDifference = z.infer<typeof fillDifference>
export type PositionDifference = z.infer<typeof positionDifference>
export type Reconciliation = z.infer<typeof reconciliation>

export interface ReconciliationRun {
  status: 'idle' | 'pending' | 'success' | 'error'
  error: Error | null
  report: Reconciliation | undefined
}

const pathOf = (accountId: string) => `/v1/accounts/${accountId}/reconciliations`
const runKey = (accountId: string) => ['reconcile', accountId] as const
const reportKey = (accountId: string, id: string) => ['reconciliation', accountId, id] as const

/** One saved report. */
export function useReconciliation(accountId: string, id: string | undefined) {
  return useQuery({
    queryKey: reportKey(accountId, id ?? ''),
    queryFn: () => request(`${pathOf(accountId)}/${encodeURIComponent(id ?? '')}`, reconciliation),
    enabled: id !== undefined,
    // A report never changes.
    staleTime: Infinity,
  })
}

/**
 * Compare the Ledger with a CSV of the Venue's records or, given null, with the Venue's API.
 *
 * There is no timeout: the gateway reads the whole trade history up to three times.
 */
export function useRunReconciliation(accountId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: runKey(accountId),
    mutationFn: (csv: File | null) =>
      request(pathOf(accountId), reconciliation, {
        method: 'POST',
        ...(csv && { headers: { 'Content-Type': 'text/csv' }, body: csv }),
      }),
    // Nothing else leads back to its report once the screen is left.
    gcTime: Infinity,
    onSuccess: (report) => queryClient.setQueryData(reportKey(accountId, report.id), report),
  })
}

/** The Account's latest run from this page, also one started before its screen was left. */
export function useLatestRun(accountId: string): ReconciliationRun | undefined {
  return useMutationState({
    filters: { mutationKey: runKey(accountId), exact: true },
    select: ({ state }): ReconciliationRun => ({
      status: state.status,
      error: state.error,
      report: state.data as Reconciliation | undefined,
    }),
  }).at(-1)
}
