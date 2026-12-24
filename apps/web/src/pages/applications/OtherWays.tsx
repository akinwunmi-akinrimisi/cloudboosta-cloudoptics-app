import { Link } from '@tanstack/react-router'
import { useId } from 'react'

import { minorText, rangeTable, reportNotYet, type DisplayRange, type DriftView, type OptionRow } from '../../api/deploy'
import { Alert, Card, cx } from '../../components/ui'
import { failed } from './useDeploy'
import { useDeployMoney } from './useDeployMoney'
import { useDrift, useOptions } from './useDeployScreens'
import { CONFIDENCE_TEXT, DEPLOY, MOVE_STATUS, deployProblem, effortText, paybackText, savingText, shortDay } from './words'
import { OTHER, REPORT } from './screenWords'

// Plan Task 33 (ADR-024 §10, screen 3): the other AWS services that could run each workload,
// compared at today's traffic. Money goes through `rangeTable` (S44) and the table has no total
// row: the options are alternatives. An option still being checked by Cloudboosta shows no number
// and no way to its plan (S47). The "Traffic changed" badge is Task 37's (GET …/drift).

/** 0 pays back (soonest first), 1 no payback worked out (no day rate, no figures), 2 never pays back. */
function paybackRank(r: OptionRow): [number, number] {
  if (r.payback === null) return [1, 0]
  if (r.payback.p50 === null) return [2, 0]
  return [0, Number(r.payback.p50)]
}

/** Recommended first; then by payback, soonest first, "doesn't pay back" last; else the API's order. */
export function sortOptions(rows: OptionRow[]): OptionRow[] {
  return rows
    .map((r, i) => ({ r, i }))
    .sort((a, b) => {
      const ra = recommended(a.r) ? 0 : 1
      const rb = recommended(b.r) ? 0 : 1
      if (ra !== rb) return ra - rb
      const [pa, ma] = paybackRank(a.r)
      const [pb, mb] = paybackRank(b.r)
      return pa - pb || ma - mb || a.i - b.i
    })
    .map((x) => x.r)
}

/**
 * The one line a row shows instead of its figures, plan, chart and wording while Cloudboosta's
 * review holds it back (S47), or null when the customer may see it. The API decides the gate
 * (#192 `deploy_views.hidden`: a gated row not approved under its key, fail closed) and sends
 * such a row as "pending" or "rejected" with every number null; a row it sends with review null
 * or "approved" is not gated. A rejected row reads the API's own label, else ours.
 */
export function withheld(r: OptionRow): string | null {
  if (r.review === 'pending') return DEPLOY.beingChecked
  if (r.review === 'rejected') return r.reason ?? DEPLOY.notRecommended
  return null
}

/** Does Cloudboosta's review hold this option back from the customer? */
export const isWithheld = (r: OptionRow) => withheld(r) !== null

/** A recommendation the customer may act on: one the review turned down is not one any more. */
function recommended(r: OptionRow): boolean {
  return r.status === 'recommended' && r.review !== 'rejected'
}

/** Can the option's page be opened? Not while being checked, nor without figures to show. */
export const hasDetail = (r: OptionRow) => !isWithheld(r) && r.status !== 'couldnt_price'

export function OtherWays({
  tenantId,
  groupId,
  connectionId,
  hasDayRate,
}: {
  tenantId: string
  groupId: string
  connectionId: string
  hasDayRate: boolean
}) {
  const options = useOptions(tenantId, groupId)
  const drift = useDrift(tenantId, groupId)
  const titleId = useId()
  const { view, fx } = useDeployMoney(tenantId, connectionId)
  if (failed(options)) {
    return (
      <Card>
        <Alert tone="error">{deployProblem(options.error)}</Alert>
      </Card>
    )
  }
  if (reportNotYet(options.error)) {
    // Before the first report (PR #192's 404 "Report not found"): the panel says so.
    return (
      <Card>
        <section role="region" aria-labelledby={titleId} className="flex flex-col gap-2">
          <h2 id={titleId} className="font-medium">
            {OTHER.title}
          </h2>
          <p className="text-sm text-secondary">{REPORT.notYet}</p>
        </section>
      </Card>
    )
  }
  if (!options.data) return null
  const data = options.data
  // Only rows the customer may see count: a withheld row's drift is not shown at all (S47).
  const visible = new Set(data.workloads.flatMap((w) => w.options.filter((o) => !isWithheld(o)).map((o) => `${w.workloadId} ${o.itemId}`)))
  const crossed = (drift.data ?? { workloads: [] }).workloads.filter((d) => d.state === 'crossed' && visible.has(`${d.workloadId} ${d.optionId}`))
  const multiple = data.workloads.length > 1
  const count = data.workloads.reduce((n, w) => n + w.options.length, 0)
  return (
    <Card>
      <section role="region" aria-labelledby={titleId} className="flex flex-col gap-4">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0">
            <h2 id={titleId} className="font-medium">
              {OTHER.title}
            </h2>
            <p className="text-sm text-secondary">{OTHER.intro}</p>
          </div>
          <Link to="/applications/$groupId/report" params={{ groupId }} className="text-sm text-link underline">
            {OTHER.reportLink}
          </Link>
        </div>
        {data.gate.status !== 'passed' && <Alert tone="info">{data.gate.message || OTHER.gateFailed}</Alert>}
        {crossed.length > 0 && <Alert tone="warning">{OTHER.trafficChangedNote}</Alert>}
        {count === 0 && <p className="text-sm text-secondary">{OTHER.empty}</p>}
        {data.workloads
          .filter((w) => w.options.length > 0)
          .map((w) => (
            <div key={w.workloadId} className="flex min-w-0 flex-col gap-2">
              {multiple && <h3 className="font-medium break-words">{w.label}</h3>}
              <OptionsTable
                groupId={groupId}
                workloadId={w.workloadId}
                label={w.label}
                rows={sortOptions(w.options)}
                crossed={crossed.filter((d) => d.workloadId === w.workloadId)}
                money={{ view, fx }}
                hasDayRate={hasDayRate}
              />
            </div>
          ))}
        {data.known.length > 0 && (
          <div className="text-sm">
            <h3 className="font-medium">{OTHER.knownTitle}</h3>
            <ul aria-label={OTHER.knownTitle} className="mt-1 flex list-disc flex-col gap-1 pl-5">
              {data.known.map((k) => (
                <li key={k.title} className="break-words">
                  <span className="font-medium">{k.title}</span>: <span className="text-secondary">{k.whyNot}</span>
                </li>
              ))}
            </ul>
          </div>
        )}
      </section>
    </Card>
  )
}

function OptionsTable({
  groupId,
  workloadId,
  label,
  rows,
  crossed,
  money,
  hasDayRate,
  linked = true,
}: {
  groupId: string
  workloadId: string
  label: string
  rows: OptionRow[]
  crossed: DriftView['workloads']
  money: { view: Parameters<typeof rangeTable>[2]; fx: Parameters<typeof rangeTable>[3] }
  hasDayRate: boolean
  linked?: boolean
}) {
  const captionId = useId()
  // Each row's saving rounded on its own (S44); the cost is one amount, shown the same way.
  const withSaving = rows.filter((r) => r.saving !== null && !isWithheld(r))
  const savings = rangeTable(
    withSaving.map((r) => r.saving!),
    null,
    money.view,
    money.fx,
  ).rows
  const saving = new Map(withSaving.map((r, i) => [r, savings[i]!]))
  const costs = rangeTable(
    rows.map((r) => {
      const c = r.effectiveMonthUsd ?? '0'
      return { p10: c, p50: c, p90: c }
    }),
    null,
    money.view,
    money.fx,
  ).rows
  return (
    <OptionsGrid
      captionId={captionId}
      label={label}
      rows={rows.map((r, i) => ({
        r,
        cost: r.effectiveMonthUsd === null ? null : costs[i]!,
        saving: saving.get(r) ?? null,
        // The drift check names the plan item (`option/variant`), as build requests do (PR #193).
        crossedOn: crossed.find((d) => d.optionId === r.itemId)?.sinceDate ?? null,
      }))}
      groupId={groupId}
      workloadId={workloadId}
      hasDayRate={hasDayRate}
      linked={linked}
    />
  )
}

/** The comparison table; the report page shows the same table without links. */
export function OptionsGrid({
  captionId,
  label,
  rows,
  groupId,
  workloadId,
  hasDayRate,
  linked,
}: {
  captionId: string
  label: string
  rows: { r: OptionRow; cost: DisplayRange | null; saving: DisplayRange | null; crossedOn: string | null }[]
  groupId: string
  workloadId: string
  hasDayRate: boolean
  linked: boolean
}) {
  const cell = 'py-2 pr-3 align-top break-words'
  return (
    <div className="overflow-x-auto" role="region" aria-label={OTHER.tableName(label)} tabIndex={0} data-options-table="">
      <table aria-labelledby={captionId} className="w-full min-w-[44rem] text-left text-sm">
        <caption id={captionId} className="sr-only">
          {OTHER.caption(label)}
        </caption>
        <thead className="text-secondary">
          <tr>
            <th scope="col" className="py-2 pr-3 font-medium">
              {OTHER.colOption}
            </th>
            <th scope="col" className="py-2 pr-3 font-medium">
              {OTHER.colCost}
            </th>
            <th scope="col" className="py-2 pr-3 font-medium">
              {OTHER.colSaving}
            </th>
            <th scope="col" className="py-2 pr-3 font-medium">
              {OTHER.colEffort}
            </th>
            <th scope="col" className="py-2 pr-3 font-medium">
              {OTHER.colPayback}
            </th>
            <th scope="col" className="py-2 pr-3 font-medium">
              {OTHER.colConfidence}
            </th>
            <th scope="col" className="py-2 font-medium">
              {OTHER.colStatus}
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map(({ r, cost, saving, crossedOn }) => (
            <tr key={`${r.optionId}/${r.variant ?? ''}`} className="border-t border-border">
              <th scope="row" className={cx(cell, 'font-normal')}>
                {linked && hasDetail(r) ? (
                  <Link
                    to="/applications/$groupId/options/$workloadId/$optionId"
                    params={{ groupId, workloadId, optionId: r.optionId }}
                    search={r.variant ? { variant: r.variant } : {}}
                    className="font-medium text-link underline"
                  >
                    {r.title}
                  </Link>
                ) : (
                  <span className="font-medium">{r.title}</span>
                )}
                {r.variant && <span className="block text-xs text-secondary">{r.variant}</span>}
              </th>
              {isWithheld(r) ? (
                // Held back: no figure, no status, no reason until Cloudboosta has looked (S47).
                <td colSpan={6} className={cx(cell, 'text-secondary')}>
                  {withheld(r)}
                </td>
              ) : (
                <>
                  <td className={cx(cell, 'tabular-nums')}>{cost ? minorText(cost, 'p50') : OTHER.noNumbers}</td>
                  <td className={cx(cell, 'tabular-nums')}>{saving ? savingText(saving) : OTHER.noNumbers}</td>
                  <td className={cell}>{r.effortDays ? effortText(r.effortDays) : ''}</td>
                  <td className={cell}>
                    {r.payback ? (
                      paybackText(r.payback)
                    ) : r.saving && !hasDayRate && linked ? (
                      <Link to="/settings" search={{ section: 'preferences' }} className="text-link underline">
                        {DEPLOY.dayRateLink}
                      </Link>
                    ) : (
                      ''
                    )}
                  </td>
                  <td className={cell}>{r.confidence ? CONFIDENCE_TEXT[r.confidence] : ''}</td>
                  <td className="py-2 align-top break-words">
                    <span className="flex flex-wrap gap-1">
                      <span
                        className={cx(
                          'rounded-full px-2 py-0.5 text-xs font-medium',
                          r.status === 'recommended' ? 'bg-good-soft text-good-ink' : 'bg-surface-2 text-secondary',
                        )}
                      >
                        {MOVE_STATUS[r.status]}
                      </span>
                      {r.review === 'approved' && (
                        <span className="rounded-full bg-accent-soft px-2 py-0.5 text-xs font-medium text-primary">{DEPLOY.reviewed}</span>
                      )}
                      {crossedOn && (
                        <span className="rounded-full bg-warning-soft px-2 py-0.5 text-xs font-medium text-warning-ink">
                          {OTHER.trafficChangedOn(shortDay(crossedOn))}
                        </span>
                      )}
                    </span>
                    {r.reason && <span className="mt-1 block text-xs text-secondary">{r.reason}</span>}
                  </td>
                </>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
