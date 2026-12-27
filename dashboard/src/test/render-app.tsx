import { render } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createQueryClient } from '@/api/query-client'
import { App } from '@/app/App'
import { createRouter } from '@/app/router'

/** The whole page, at the path in `window.location.hash`. */
export function renderApp() {
  render(<App queryClient={createQueryClient()} router={createRouter()} />)
  return userEvent.setup()
}
