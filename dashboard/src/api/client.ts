import { z } from 'zod'

// Zod otherwise probes for eval, which the Content-Security-Policy blocks and logs.
z.config({ jitless: true })

/** An answer other than 2xx. Its message is the gateway's own, fit to show. */
export class GatewayError extends Error {
  readonly status: number
  /** The parts of the message, one for each thing that is wrong. */
  readonly reasons: readonly string[]

  constructor(status: number, reasons: readonly string[]) {
    super(reasons.join('. '))
    this.name = 'GatewayError'
    this.status = status
    this.reasons = reasons
  }
}

export function isSignedOut(error: unknown): boolean {
  return error instanceof GatewayError && error.status === 401
}

/** Call the gateway with the session cookie and check the body it answers with. */
export async function request<T>(
  path: string,
  schema: z.ZodType<T>,
  init?: RequestInit,
): Promise<T> {
  const response = await send(path, init)
  return schema.parse(await response.json())
}

/** Call the gateway for an answer without a body. */
export async function requestNothing(path: string, init?: RequestInit): Promise<void> {
  await send(path, init)
}

export function jsonBody(method: 'POST' | 'PUT', body: unknown): RequestInit {
  return {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }
}

async function send(path: string, init?: RequestInit): Promise<Response> {
  const response = await fetch(path, init)
  if (!response.ok) {
    throw new GatewayError(response.status, await errorReasons(response))
  }
  return response
}

const errorBody = z.object({
  detail: z.union([
    z.string().transform((reason) => [reason]),
    z.array(z.union([z.string(), z.object({ msg: z.string() }).transform(({ msg }) => msg)])),
  ]),
})

async function errorReasons(response: Response): Promise<string[]> {
  const body = errorBody.safeParse(await response.json().catch(() => null))
  return body.success ? body.data.detail : [`The gateway answered ${response.status}`]
}
