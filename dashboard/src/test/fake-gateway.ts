import { act } from '@testing-library/react'
import { vi } from 'vitest'
import type { Account } from '@/api/accounts'
import type { StreamMessage } from '@/api/account-stream'

export const PASSWORD = 'correct horse'

/** A gateway for the page to talk to, in place of `fetch` and `WebSocket`. */
export class FakeGateway {
  accounts: Account[] = []
  isSignedIn = false
  isReachable = true
  readonly streams: FakeStream[] = []
  /** Answers for further paths, by method and path, such as `GET /v1/backtests`. */
  readonly answers = new Map<string, (body: RequestInit['body']) => Response>()

  install(): this {
    vi.stubGlobal('fetch', (path: string, init?: RequestInit) => this.answer(path, init))
    const { streams } = this
    vi.stubGlobal(
      'WebSocket',
      class extends FakeStream {
        constructor(url: URL) {
          super(url)
          streams.push(this)
        }
      },
    )
    return this
  }

  /** The streams that the page has not closed. */
  get openStreams(): FakeStream[] {
    return this.streams.filter((stream) => !stream.isClosed)
  }

  get lastStream(): FakeStream {
    const stream = this.streams.at(-1)
    if (!stream) {
      throw new Error('the page opened no stream')
    }
    return stream
  }

  private async answer(path: string, init: RequestInit = {}): Promise<Response> {
    // Long enough for the page to show that it is waiting, as with a real gateway.
    await new Promise((resolve) => setTimeout(resolve, 10))
    if (!this.isReachable) {
      throw new TypeError('Failed to fetch')
    }
    return this.respond(`${init.method ?? 'GET'} ${path}`, init.body)
  }

  private respond(request: string, body: RequestInit['body']): Response {
    if (request === 'POST /v1/sessions') {
      const { username, password } = JSON.parse(String(body))
      if (password !== PASSWORD) {
        return Response.json({ detail: 'Wrong username or password' }, { status: 401 })
      }
      this.isSignedIn = true
      return Response.json({ username, role: 'user' }, { status: 201 })
    }
    if (request === 'DELETE /v1/sessions') {
      this.isSignedIn = false
      return new Response(null, { status: 204 })
    }
    if (!this.isSignedIn) {
      return Response.json({ detail: 'Not authenticated' }, { status: 401 })
    }
    if (request === 'GET /v1/accounts') {
      return Response.json(this.accounts)
    }
    return (
      this.answers.get(request)?.(body) ?? Response.json({ detail: 'Not Found' }, { status: 404 })
    )
  }
}

export class FakeStream {
  onmessage: ((event: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  isClosed = false
  readonly url: URL

  constructor(url: URL) {
    this.url = url
  }

  close() {
    this.isClosed = true
  }

  /** Deliver messages from the gateway. */
  send(...messages: (StreamMessage | string)[]) {
    act(() => {
      for (const message of messages) {
        this.onmessage?.({ data: typeof message === 'string' ? message : JSON.stringify(message) })
      }
    })
  }

  /** End the stream from the gateway's side, or refuse to open it. */
  end() {
    act(() => {
      this.isClosed = true
      this.onclose?.()
    })
  }
}
