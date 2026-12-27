import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { z } from 'zod'
import { jsonBody, request } from '@/api/client'

const REFRESH_MS = 5_000
const TIMEOUT_MS = 10_000

const killSwitch = z.object({ is_engaged: z.boolean(), engaged_at: z.string().nullable() })

export type KillSwitch = z.infer<typeof killSwitch>
export type KillSwitchAction = 'engage' | 'release'

const accountPath = (accountId: string) => `/v1/accounts/${accountId}/kill-switch`

/** The Account's own Kill switch. */
export function useKillSwitch(accountId: string) {
  return useSwitchAt(accountPath(accountId))
}

/** The Kill switch over every Account, which only an Operator can set. */
export function useGlobalKillSwitch() {
  return useSwitchAt('/v1/kill-switch')
}

export function useSetKillSwitch(accountId: string) {
  const queryClient = useQueryClient()
  const path = accountPath(accountId)
  const queryKey = keyOf(path)
  return useMutation({
    mutationFn: (action: KillSwitchAction) =>
      request(path, killSwitch, {
        ...jsonBody('POST', { action }),
        signal: AbortSignal.timeout(TIMEOUT_MS),
      }),
    onSuccess: async (changed) => {
      // A read under way may still carry the state from before.
      await queryClient.cancelQueries({ queryKey })
      queryClient.setQueryData(queryKey, changed)
    },
    // It may have arrived although no answer came back.
    onError: () => void queryClient.invalidateQueries({ queryKey }),
  })
}

function useSwitchAt(path: string) {
  return useQuery({
    queryKey: keyOf(path),
    queryFn: () => request(path, killSwitch, { signal: AbortSignal.timeout(TIMEOUT_MS) }),
    // No stream reports a Kill switch, and another tab or an Operator may set it.
    refetchInterval: REFRESH_MS,
    // The next refresh is the retry, so that a failure shows at once.
    retry: false,
  })
}

const keyOf = (path: string) => ['kill-switch', path] as const
