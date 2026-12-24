import { useQuery } from '@tanstack/react-query'

import { useApi } from '../../app/context'
import { useDeployAdvice } from './useDeploy'

// Reads for the PR 10b screens (plan Tasks 33 and 34), with the same rules as useDeploy.ts: nothing
// is asked without deployment advice on the workspace; a 404 means "not there".

const QUIET = { retry: false, staleTime: 30_000, refetchOnWindowFocus: false } as const

export const optionsKey = (tenantId: string, groupId: string) => ['deploy-options', tenantId, groupId] as const
export const driftKey = (tenantId: string, groupId: string) => ['deploy-drift', tenantId, groupId] as const
export const buildRequestsKey = (tenantId: string, groupId: string) => ['deploy-build-requests', tenantId, groupId] as const
export const reportKey = (tenantId: string, groupId: string) => ['deploy-report', tenantId, groupId] as const
/** Every break-even curve of one application (the key's first part). */
export const breakEvenKey = (tenantId: string, groupId: string) => ['deploy-break-even', tenantId, groupId] as const

export function useOptions(tenantId: string, groupId: string) {
  const api = useApi()
  const advice = useDeployAdvice(tenantId)
  return useQuery({ queryKey: optionsKey(tenantId, groupId), queryFn: () => api.getOptions(tenantId, groupId), enabled: advice, ...QUIET })
}

export function useDrift(tenantId: string, groupId: string) {
  const api = useApi()
  const advice = useDeployAdvice(tenantId)
  return useQuery({ queryKey: driftKey(tenantId, groupId), queryFn: () => api.getDrift(tenantId, groupId), enabled: advice, ...QUIET })
}

export function useOptionDetail(tenantId: string, groupId: string, workloadId: string, optionId: string, variant: string | null) {
  const api = useApi()
  const advice = useDeployAdvice(tenantId)
  return useQuery({
    queryKey: ['deploy-option', tenantId, groupId, workloadId, optionId, variant],
    queryFn: () => api.getOptionDetail(tenantId, groupId, workloadId, optionId, variant),
    enabled: advice,
    ...QUIET,
  })
}

export function useBreakEven(tenantId: string, groupId: string, workloadId: string, optionId: string, variant: string | null, enabled = true) {
  const api = useApi()
  const advice = useDeployAdvice(tenantId)
  return useQuery({
    queryKey: [...breakEvenKey(tenantId, groupId), workloadId, optionId, variant],
    queryFn: () => api.getBreakEven(tenantId, groupId, workloadId, optionId, variant),
    enabled: advice && enabled,
    ...QUIET,
  })
}

export function useBuildRequests(tenantId: string, groupId: string) {
  const api = useApi()
  const advice = useDeployAdvice(tenantId)
  return useQuery({
    queryKey: buildRequestsKey(tenantId, groupId),
    queryFn: () => api.listBuildRequests(tenantId, groupId),
    enabled: advice,
    ...QUIET,
  })
}

export function useDeployReport(tenantId: string, groupId: string) {
  const api = useApi()
  const advice = useDeployAdvice(tenantId)
  return useQuery({ queryKey: reportKey(tenantId, groupId), queryFn: () => api.getDeployReport(tenantId, groupId), enabled: advice, ...QUIET })
}
