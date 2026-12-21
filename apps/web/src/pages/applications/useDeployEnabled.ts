import { providerOf } from '../../lib/providers'
import { useWorkspace } from '../Workspace'
import { useCloudWatch } from './useDeploy'

/**
 * Does this workspace have deployment advice? There is no flag route: every S5b route answers 404
 * for a workspace that is not listed, so the first AWS connection with the map on is asked for its
 * CloudWatch figures, and any answer but success means "no" (a workspace without the map has no
 * deployment advice either). Workspace-wide screens (the day rate) use it.
 */
export function useDeployEnabled(): boolean {
  const { tenantId, connections } = useWorkspace()
  const first = connections.data?.find((c) => providerOf(c.provider) === 'aws' && c.mapAccess === 'on' && c.status !== 'disconnected')
  const probe = useCloudWatch(tenantId ?? '', first?.id ?? '', tenantId !== null && first !== undefined)
  return probe.data !== undefined
}
