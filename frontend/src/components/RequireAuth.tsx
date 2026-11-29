import { Navigate, Outlet, useLocation } from 'react-router'

import { useMe } from '../hooks'
import { QueryBoundary } from './QueryBoundary'

const Gate = () => {
  const { data } = useMe()
  const { pathname, search } = useLocation()

  return data ? <Outlet /> : <Navigate to="/login" replace state={{ from: `${pathname}${search}` }} />
}

export const RequireAuth = () => (
  <QueryBoundary>
    <Gate />
  </QueryBoundary>
)
