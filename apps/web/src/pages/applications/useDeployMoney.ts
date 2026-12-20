import { costFx } from '../../api/costmap'
import type { CurrencyMode, FxRate } from '../../lib/currency'
import { useWorkspace } from '../Workspace'
import { useMapCosts } from './CostSummary'

/** The viewer's currency mode and the rate at which a connection's costs are shown. */
export function useDeployMoney(tenantId: string, connectionId: string): { view: CurrencyMode; fx: FxRate | null } {
  const { me } = useWorkspace()
  const costs = useMapCosts(tenantId)
  return {
    view: me?.preferredCurrencyView ?? 'both',
    fx: costFx(costs.data?.find((c) => c.connectionId === connectionId)?.fx ?? null),
  }
}
