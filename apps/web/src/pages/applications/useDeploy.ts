import { useQuery } from '@tanstack/react-query'

import { useApi } from '../../app/context'

// Reads for the S5b screens. Each is quiet when the API says "not available for this workspace" (or
// does not have the route yet): `data` stays undefined and nothing is shown, so a web deploy that
// comes before the API's never shows half a feature, and a workspace that is not listed never
// sees an error for something it does not have.

export const profileKey = (tenantId: string, groupId: string) => ['deploy-profile', tenantId, groupId] as const
export const cloudWatchKey = (tenantId: string, connectionId: string) => ['deploy-cloudwatch', tenantId, connectionId] as const
export const movesKey = (tenantId: string, groupId: string) => ['deploy-moves', tenantId, groupId] as const

const QUIET = { retry: false, staleTime: 30_000, refetchOnWindowFocus: false } as const

export function useProfile(tenantId: string, groupId: string) {
  const api = useApi()
  return useQuery({ queryKey: profileKey(tenantId, groupId), queryFn: () => api.getProfile(tenantId, groupId), ...QUIET })
}

export function useCloudWatch(tenantId: string, connectionId: string, enabled = true) {
  const api = useApi()
  return useQuery({
    queryKey: cloudWatchKey(tenantId, connectionId),
    queryFn: () => api.getCloudWatch(tenantId, connectionId),
    enabled: enabled && connectionId !== '',
    ...QUIET,
  })
}

export function useMoves(tenantId: string, groupId: string) {
  const api = useApi()
  return useQuery({ queryKey: movesKey(tenantId, groupId), queryFn: () => api.getMoves(tenantId, groupId), ...QUIET })
}
