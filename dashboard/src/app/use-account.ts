import { useOutletContext } from 'react-router'
import type { Account } from '@/api/accounts'

/** The Account the current screen is for. */
export function useAccount(): Account {
  return useOutletContext<Account>()
}
