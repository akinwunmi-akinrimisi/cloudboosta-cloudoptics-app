import { costFx } from '../../api/costmap'
import { modeFor, type CurrencyMode, type FxRate } from '../../lib/currency'
import { useWorkspace } from '../Workspace'
import { useMapCosts } from './CostSummary'

/** The viewer's currency mode and the rate at which a connection's costs are shown. */
export function useDeployMoney(tenantId: string, connectionId: string): { view: CurrencyMode; fx: FxRate | null } {
  const { me } = useWorkspace()
  const costs = useMapCosts(tenantId)
  return {
    view: modeFor(me?.currency),
    fx: costFx(costs.data?.find((c) => c.connectionId === connectionId)?.fx ?? null),
  }
}
