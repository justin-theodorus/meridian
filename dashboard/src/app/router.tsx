import { createHashRouter, Navigate } from 'react-router'
import { AccountLayout } from '@/app/AccountLayout'
import { Home } from '@/app/Home'
import { screens } from '@/app/screens'

// In the fragment, so that the gateway serves one page and answers 404 to every other path.
export function createRouter() {
  return createHashRouter([
    { path: '/', element: <Home /> },
    {
      path: '/accounts/:accountId',
      element: <AccountLayout />,
      children: [
        { index: true, element: <Navigate to={screens[0]?.path ?? '/'} replace /> },
        // Leaves room for paths below a screen's own.
        ...screens.map(({ path, Component }) => ({ path: `${path}/*`, element: <Component /> })),
      ],
    },
    { path: '*', element: <Navigate to="/" replace /> },
  ])
}
