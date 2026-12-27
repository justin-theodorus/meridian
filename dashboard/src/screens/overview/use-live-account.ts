import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useReducer } from 'react'
import { openAccountStream } from '@/api/account-stream'
import { ACCOUNTS_KEY } from '@/api/accounts'
import {
  INITIAL_LIVE_ACCOUNT,
  type LiveAccount,
  updateLiveAccount,
} from '@/screens/overview/live-account'

/** The component using it must be remounted for another Account, so that no data is carried over. */
export function useLiveAccount(accountId: string): LiveAccount {
  const queryClient = useQueryClient()
  const [state, dispatch] = useReducer(updateLiveAccount, INITIAL_LIVE_ACCOUNT)
  useEffect(
    () =>
      openAccountStream(accountId, {
        onMessage: dispatch,
        onDisconnect: () => {
          dispatch({ type: 'disconnected' })
          // The session may have ended, which only an HTTP answer tells.
          void queryClient.invalidateQueries({ queryKey: ACCOUNTS_KEY })
        },
        onUnreadable: () => dispatch({ type: 'unreadable' }),
      }),
    [accountId, queryClient],
  )
  return state
}
