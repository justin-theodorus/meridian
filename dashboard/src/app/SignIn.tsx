import type { SyntheticEvent } from 'react'
import { GatewayError } from '@/api/client'
import { useSignIn } from '@/api/session'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Field, FieldError, FieldGroup, FieldLabel } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Spinner } from '@/components/ui/spinner'

export function SignIn() {
  const signIn = useSignIn()

  function submit(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    signIn.mutate({
      username: String(form.get('username')),
      password: String(form.get('password')),
    })
  }

  return (
    <main className="flex min-h-svh items-center justify-center p-6">
      <Card className="w-full max-w-sm">
        <CardHeader>
          <CardTitle>Meridian</CardTitle>
          <CardDescription>Sign in to your trading desk.</CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={submit}>
            <FieldGroup>
              <Field>
                <FieldLabel htmlFor="username">Username</FieldLabel>
                <Input id="username" name="username" autoComplete="username" required />
              </Field>
              <Field>
                <FieldLabel htmlFor="password">Password</FieldLabel>
                <Input
                  id="password"
                  name="password"
                  type="password"
                  autoComplete="current-password"
                  required
                />
              </Field>
              {signIn.error && <FieldError>{failureMessage(signIn.error)}</FieldError>}
              <Button type="submit" disabled={signIn.isPending}>
                {signIn.isPending && <Spinner data-icon="inline-start" />}
                Sign in
              </Button>
            </FieldGroup>
          </form>
        </CardContent>
      </Card>
    </main>
  )
}

function failureMessage(error: Error): string {
  if (!(error instanceof GatewayError)) {
    return 'Could not reach the gateway. Try again.'
  }
  // A 422 is a username no User can have.
  return error.status === 422 ? 'Wrong username or password' : error.message
}
