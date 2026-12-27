import { LogOut } from 'lucide-react'
import type { ReactNode } from 'react'
import { useSignOut } from '@/api/session'
import { Button } from '@/components/ui/button'
import { FieldError } from '@/components/ui/field'
import { Spinner } from '@/components/ui/spinner'

export function AppHeader({ children }: { children?: ReactNode }) {
  const signOut = useSignOut()
  return (
    <header className="sticky top-0 z-40 flex flex-wrap items-center gap-3 border-b bg-background px-4 py-2 md:px-6">
      <span className="font-heading font-semibold">Meridian</span>
      {children}
      <div className="ml-auto flex items-center gap-3">
        {signOut.error && <FieldError>Could not sign out. Try again.</FieldError>}
        <Button variant="outline" onClick={() => signOut.mutate()} disabled={signOut.isPending}>
          {signOut.isPending ? (
            <Spinner data-icon="inline-start" />
          ) : (
            <LogOut data-icon="inline-start" />
          )}
          Sign out
        </Button>
      </div>
    </header>
  )
}
