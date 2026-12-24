import { toCsv, type CsvValue } from '../lib/csv'
import { workspaceProviders } from '../lib/providers'
import type { Api, CostDimension, ExportRequest } from './types'

const lastDay = (month: string) =>
  new Date(Date.UTC(Number(month.slice(0, 4)), Number(month.slice(5, 7)), 0)).toISOString().slice(0, 10)

/** A small CSV made from what the demo shows, in the API's columns (the demo has no bills to read). */
export async function demoCsv(api: Api, tenantId: string, request: ExportRequest): Promise<{ csv: string; rows: number }> {
  let header: string[]
  let rows: CsvValue[][]
  // The demo's cost figures are not split by cloud: rows are the workspace's one provider, or
  // AWS. The API adds provider as the last column of every export (budgets: providers).
  const providers = workspaceProviders(await api.listConnections(tenantId))
  const costProvider = providers.length === 1 ? (providers[0] ?? 'aws') : 'aws'
  // Converted columns are in the reader's currency, named with it, then the row's rate, its
  // basis, date and whether it was estimated, before provider, as the API writes them (CUR AC4;
  // review B3, S2). No rate: empty cells, never USD (fail closed).
  const current = await api.fxCurrent(tenantId)
  const ccy = current.currency.toLowerCase()
  const quote = current.quote
  const converted = (amount: string) => [`${amount}_in_${ccy}`, `rate_${ccy}_per_usd`, 'rate_basis', 'rate_date', 'rate_estimated', 'provider']
  // The rate as the API sends it (a decimal string, six places), with where it came from.
  const rateCells: CsvValue[] = quote === null ? [null, null, null, null] : [quote.rate, quote.basis, quote.rateDate, quote.estimated]
  // Amounts converted and rounded once by the API (the demo's POST /fx/show), never here.
  const localAll = async (usd: (number | null)[]): Promise<(number | null)[]> => {
    if (quote === null || usd.length === 0) return usd.map(() => null)
    const shown = (await api.showMoney(tenantId, usd.map((u) => ({ usd: String(u ?? 0) })))).amounts
    return usd.map((u, i) => (u === null || shown[i]?.noRate ? null : Number(shown[i]!.amount)))
  }
  if (request.kind === 'costs') {
    const month = request.start.slice(0, 7)
    const current = new Date().toISOString().slice(0, 7)
    const ended = month < current ? month : null
    if (request.granularity === 'day') {
      const daily = await api.costDaily(tenantId, 92, ended)
      header = ['period_start', 'period_end', 'amortised_cost_usd', 'provider']
      rows = daily.points
        .filter((p) => p.date >= request.start && p.date <= request.end)
        .map((p) => [p.date, p.date, p.amount, costProvider])
    } else {
      const group = (request.groupBy ?? ['service']).find((g): g is CostDimension =>
        ['service', 'account', 'region'].includes(g),
      )
      const key = group === 'service' ? ['service_code', 'service_name'] : group === 'account' ? ['account_id', 'account_name'] : group ? ['region'] : []
      header = ['period_start', 'period_end', ...key, 'amortised_cost_usd', ...converted('amortised_cost')]
      const end = request.end < lastDay(month) ? request.end : lastDay(month)
      if (group) {
        const breakdown = await api.costBreakdown(tenantId, group, 50, ended)
        // Each item day by day, as the API converted it (CUR AC7; review B2).
        const local = (s: { amount: string; noRate: boolean } | null | undefined) =>
          quote === null || !s || s.noRate ? null : Number(s.amount)
        rows = breakdown.items
          .filter((i) => i.key !== 'other')
          .map((i) => [request.start, end, ...(key.length === 2 ? [i.key, i.label] : [i.key]), i.amount, local(i.shown), ...rateCells, costProvider])
      } else {
        const summary = await api.costSummary(tenantId, ended)
        const usd = summary.monthToDate?.effective ?? 0
        const s = summary.monthToDate?.effectiveShown
        rows = [[request.start, end, usd, quote === null || !s || s.noRate ? null : Number(s.amount), ...rateCells, costProvider]]
      }
    }
  } else if (request.kind === 'recommendations') {
    const recs = (await api.listRecommendations(tenantId, { status: request.status ?? 'open' })).filter(
      (r) => (!request.ruleId || r.ruleId === request.ruleId) && (!request.risk || r.riskLevel === request.risk),
    )
    header = ['id', 'title', 'rule_id', 'status', 'account_id', 'region', 'resource_id', 'savings_usd_month', `savings_in_${ccy}_month`, 'risk_level', 'confidence', 'evidence_summary', ...converted('savings').slice(1)]
    const local = await localAll(recs.map((r) => r.savingsUsdMonth))
    rows = recs.map((r, i) => [
        r.id,
        r.title,
        r.ruleId,
        r.status,
        r.accountId,
        r.regionId,
        r.resourceId,
        r.savingsUsdMonth,
        local[i],
        r.riskLevel,
        r.confidence,
        r.evidence.map((e) => `${String(e.kind)}: ${String(e.value ?? '')}`).join('; '),
        ...rateCells,
        r.provider ?? 'aws',
      ])
  } else if (request.kind === 'anomalies') {
    const anomalies = await api.listAnomalies(tenantId, request.status ?? undefined)
    header = ['date', 'account_id', 'account_name', 'service_name', 'actual_usd', 'expected_usd', 'impact_usd', 'status', 'note', ...converted('impact')]
    const local = await localAll(anomalies.map((a) => a.impactUsd))
    rows = anomalies.map((a, i) => [a.date, a.accountId, a.accountName, a.serviceName, a.actualUsd, a.expectedUsd, a.impactUsd, a.status, a.note, local[i], ...rateCells, a.provider ?? 'aws'])
  } else {
    const budgets = await api.listBudgets(tenantId)
    const [amountIn, ...rateNames] = converted('amount').slice(0, -1)
    header = ['name', 'currency', 'amount', 'status', 'actual', 'actual_usd', 'forecast', amountIn!, `actual_in_${ccy}`, ...rateNames, 'providers']
    // A budget's amount converts through USD at today's rate (CUR AC8).
    const amounts = await localAll(budgets.map((b) => b.amountUsd))
    const actuals = await localAll(budgets.map((b) => b.actualUsd))
    rows = budgets.map((b, i) => [b.name, b.currency, b.amount, b.status, b.actual, b.actualUsd, b.forecast, amounts[i], actuals[i], ...rateCells, providers.join(' ')])
  }
  return { csv: toCsv(header, rows), rows: rows.length }
}
