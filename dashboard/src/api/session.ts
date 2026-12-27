import { useMutation, useQueryClient } from '@tanstack/react-query'
import { z } from 'zod'
import { jsonBody, request, requestNothing } from '@/api/client'

const signedIn = z.object({ username: z.string(), role: z.enum(['user', 'operator']) })

export interface Credentials {
  username: string
  password: string
}

export function useSignIn() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (credentials: Credentials) =>
      request('/v1/sessions', signedIn, jsonBody('POST', credentials)),
    // Does not keep the password in memory.
    gcTime: 0,
    // Drops what another User may have left behind, and reads the Accounts again.
    onSuccess: () => queryClient.resetQueries(),
  })
}

export function useSignOut() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: () => requestNothing('/v1/sessions', { method: 'DELETE' }),
    onSuccess: () => queryClient.resetQueries(),
  })
}
