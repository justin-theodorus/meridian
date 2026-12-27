import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { createQueryClient } from '@/api/query-client'
import { App } from '@/app/App'
import { createRouter } from '@/app/router'
import '@/index.css'

const root = document.getElementById('root')
if (!root) {
  throw new Error('the page has no root element')
}
createRoot(root).render(
  <StrictMode>
    <App queryClient={createQueryClient()} router={createRouter()} />
  </StrictMode>,
)
