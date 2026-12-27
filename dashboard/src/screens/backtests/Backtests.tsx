import { lazy, Suspense } from 'react'
import { Route, Routes } from 'react-router'
import { Skeleton } from '@/components/ui/skeleton'
import { BacktestList } from '@/screens/backtests/BacktestList'

// On its own, because the chart library is larger than the rest of the page.
const BacktestView = lazy(() => import('@/screens/backtests/BacktestView'))

export function Backtests() {
  return (
    <Suspense fallback={<Skeleton className="h-96 w-full" />}>
      <Routes>
        <Route index element={<BacktestList />} />
        <Route path=":backtestId" element={<BacktestView />} />
      </Routes>
    </Suspense>
  )
}
