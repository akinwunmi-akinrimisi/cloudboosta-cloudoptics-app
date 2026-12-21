import { useQuery } from '@tanstack/react-query'

import { notAvailable } from '../../api/deploy'
import { useApi } from '../../app/context'

// Reads for the S5b screens. The workspace says whether it has deployment advice (`deployAdvice` on
// the tenant: the flag is on and the workspace is listed): without it nothing is asked and nothing
// is shown, so a web deploy that comes before the API's never shows half a feature. A 404 is still
// read as "not there" (an API without the route); any other failure is shown as an error, never
// mistaken for "off".

export const profileKey = (tenantId: string, groupId: string) => ['deploy-profile', tenantId, groupId] as const
export const cloudWatchKey = (tenantId: string, connectionId: string) => ['deploy-cloudwatch', tenantId, connectionId] as const
export const movesKey = (tenantId: string, groupId: string) => ['deploy-moves', tenantId, groupId] as const

/** Does this workspace have deployment advice? False until the workspace has been read. */
export function useDeployAdvice(tenantId: string): boolean {
  const api = useApi()
  // The same query (key and function) as useWorkspace's, so it is one request.
  const tenant = useQuery({ queryKey: ['tenant', tenantId], queryFn: () => api.getTenant(tenantId), enabled: tenantId !== '' })
  return tenant.data?.deployAdvice === true
}

/** A read that failed for a reason other than "not available": the screens show an error for it. */
export const failed = (q: { error: unknown }): boolean => q.error != null && !notAvailable(q.error)

const QUIET = { retry: false, staleTime: 30_000, refetchOnWindowFocus: false } as const

export function useProfile(tenantId: string, groupId: string) {
  const api = useApi()
  const advice = useDeployAdvice(tenantId)
  return useQuery({ queryKey: profileKey(tenantId, groupId), queryFn: () => api.getProfile(tenantId, groupId), enabled: advice, ...QUIET })
}

export function useCloudWatch(tenantId: string, connectionId: string, enabled = true) {
  const api = useApi()
  const advice = useDeployAdvice(tenantId)
  return useQuery({
    queryKey: cloudWatchKey(tenantId, connectionId),
    queryFn: () => api.getCloudWatch(tenantId, connectionId),
    enabled: advice && enabled && connectionId !== '',
    ...QUIET,
  })
}

export function useMoves(tenantId: string, groupId: string) {
  const api = useApi()
  const advice = useDeployAdvice(tenantId)
  return useQuery({ queryKey: movesKey(tenantId, groupId), queryFn: () => api.getMoves(tenantId, groupId), enabled: advice, ...QUIET })
}
