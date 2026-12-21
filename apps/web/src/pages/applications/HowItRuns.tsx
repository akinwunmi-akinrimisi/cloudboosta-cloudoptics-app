import { useId } from 'react'

import type { ProfileFeatures, WorkloadProfile } from '../../api/deploy'
import { exactUsd } from '../../api/deploy'
import { Alert, Card } from '../../components/ui'
import { CloudWatchOptIn } from './CloudWatchOptIn'
import { FixLink } from './FixLink'
import { failed, useProfile } from './useDeploy'
import { AXIS_HOURS, DAYS, DAYS_SHORT, DEPLOY, deployProblem, HOW, busyWords, num, hourLabel, perMinute, historyShort, shortDay, tierLabel, weeklyDescription } from './words'

// ADR-024 §10, screen 1: how an application runs today. A weekly-shape heat grid (with its table),
// how busy it gets, the scaling settings we read, what we couldn't check, and the CloudWatch charge.
// Shown only when the API has deployment advice for this workspace.

export function HowItRuns({
  tenantId,
  groupId,
  connectionId,
  isAdmin,
  canWrite,
}: {
  tenantId: string
  groupId: string
  connectionId: string
  isAdmin: boolean
  canWrite: boolean
}) {
  const profile = useProfile(tenantId, groupId)
  const titleId = useId()
  if (failed(profile)) {
    return (
      <Card>
        <Alert tone="error">{deployProblem(profile.error)}</Alert>
      </Card>
    )
  }
  if (!profile.data) return null
  const { workloads, cloudwatch } = profile.data
  return (
    <Card>
      <section aria-labelledby={titleId} className="flex flex-col gap-5" role="region">
        <h2 id={titleId} className="font-medium">
          {DEPLOY.howItRunsTitle}
        </h2>
        {workloads.map((w) => (
          <Workload key={w.workloadId} w={w} multiple={workloads.length > 1} canWrite={canWrite} />
        ))}
        <div className="flex flex-col gap-2 text-sm">
          <h3 className="font-medium">{HOW.chargeTitle}</h3>
          {cloudwatch.paused && <Alert tone="warning">{DEPLOY.paused}</Alert>}
          {cloudwatch.monthUsd === null ? (
            <p className="text-secondary">{HOW.chargeNone}</p>
          ) : (
            <p>
              {HOW.thisMonth(exactUsd(cloudwatch.monthUsd), num(cloudwatch.metricsThisMonth), num(cloudwatch.capMetrics))}
            </p>
          )}
          <CloudWatchOptIn tenantId={tenantId} connectionId={connectionId} isAdmin={isAdmin} />
        </div>
      </section>
    </Card>
  )
}

function Workload({ w, multiple, canWrite }: { w: WorkloadProfile; multiple: boolean; canWrite: boolean }) {
  const f = w.features
  const headingId = useId()
  return (
    <div className="flex min-w-0 flex-col gap-4 text-sm" role="group" aria-labelledby={headingId}>
      <h3 id={headingId} className="font-medium break-words">
        {multiple ? w.label : `${w.label} (${historyShort(w.historyDays)})`}
      </h3>
      {multiple && <p className="text-secondary">{historyShort(w.historyDays)}</p>}
      {w.historyDays < 28 && <Alert tone="info">{HOW.notEnoughHistory}</Alert>}
      {w.overLimit && <Alert tone="warning">{HOW.overLimit}</Alert>}
      {f.weekly && f.weekly.length === 168 && <WeeklyShape weekly={f.weekly} />}
      <Rates f={f} />
      <div>
        <h4 className="font-medium">{HOW.scalingTitle}</h4>
        {w.scaling && w.scaling.length > 0 ? (
          <dl className="mt-1 grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)] gap-x-4 gap-y-1">
            {w.scaling.map((l) => (
              <div key={l.label} className="contents">
                <dt className="text-secondary break-words">{l.label}</dt>
                <dd className="break-words">{l.value}</dd>
              </div>
            ))}
          </dl>
        ) : (
          <p className="mt-1 text-secondary">{HOW.noScaling}</p>
        )}
      </div>
      <div>
        <h4 className="font-medium">{HOW.couldntCheckTitle}</h4>
        {w.couldntCheck.length === 0 ? (
          <p className="mt-1 text-secondary">{HOW.nothingCouldntCheck}</p>
        ) : (
          <ul aria-label={HOW.couldntCheckTitle} className="mt-1 flex flex-col gap-2">
            {w.couldntCheck.map((c) => (
              <li key={c.key}>
                <span className="font-medium">{c.item}</span>
                <span className="block text-secondary">{c.detail}</span>
                <FixLink fix={c.fix} canAnswer={canWrite} />
              </li>
            ))}
          </ul>
        )}
      </div>
      <div>
        <h4 className="font-medium">{HOW.tiersTitle}</h4>
        <ul className="mt-1 flex flex-col gap-0.5 text-secondary">
          {Object.entries(w.tierDates).map(([tier, date]) => (
            <li key={tier}>
              {tierLabel(tier)}: {shortDay(date)}
            </li>
          ))}
        </ul>
      </div>
    </div>
  )
}

function Rates({ f }: { f: ProfileFeatures }) {
  if (f.reqMonth === 0) return <p className="text-secondary">{HOW.noTraffic}</p>
  const items: [string, number | null][] = [
    [HOW.typical, f.rateP50M],
    [HOW.busy, f.rateP95M],
    [HOW.busiestMinute, f.rateMaxM],
  ]
  return (
    <div>
      <h4 className="font-medium">{HOW.rateTitle}</h4>
      <dl className="mt-1 grid grid-cols-3 gap-3">
        {items.map(([label, value]) => (
          <div key={label} className="min-w-0 rounded-sm bg-surface-2 p-2">
            <dt className="text-secondary">{label}</dt>
            <dd className="font-medium tabular-nums">{value === null ? DEPLOY.couldntCheck : perMinute(value)}</dd>
          </div>
        ))}
      </dl>
      <p className="mt-1 text-xs text-secondary">{HOW.rateUnit}</p>
      <p className="mt-2">
        {f.busyShare === null ? HOW.busyShareUnknown(DEPLOY.couldntCheck) : HOW.busyShareKnown(busyWords(f.busyShare))}
        {f.quietHourShare !== null && ` ${HOW.quietShare(Math.round(f.quietHourShare * 100))}`}
      </p>
    </div>
  )
}

/** The picture of the week (Monday first) and, after it, every hour as a table. */
function WeeklyShape({ weekly }: { weekly: number[] }) {
  const max = Math.max(...weekly, 0.0001)
  return (
    <div>
      <h4 className="font-medium">{HOW.weeklyShape}</h4>
      <p className="text-secondary">
        {HOW.weeklyIntro} {HOW.busiestIs(Math.round(max * 100))}
      </p>
      <div data-testid="heat-axes" className="mt-2 grid grid-cols-[auto_minmax(0,1fr)] gap-x-2 text-xs text-secondary">
        <div aria-hidden="true" />
        <div aria-hidden="true" className="grid" style={{ gridTemplateColumns: 'repeat(24, minmax(0, 1fr))' }}>
          {Array.from({ length: 24 }, (_, h) => (
            <span key={h} className="tabular-nums">
              {(AXIS_HOURS as readonly number[]).includes(h) ? String(h).padStart(2, '0') : ''}
            </span>
          ))}
        </div>
        <div aria-hidden="true" className="grid" style={{ gridTemplateRows: 'repeat(7, 1rem)', gap: '1px' }}>
          {DAYS_SHORT.map((d) => (
            <span key={d} className="leading-4">
              {d}
            </span>
          ))}
        </div>
        <div
          role="img"
          aria-label={weeklyDescription(weekly)}
          className="grid max-w-full gap-px border border-border-strong bg-border-strong"
          style={{ gridTemplateColumns: 'repeat(24, minmax(0, 1fr))' }}
        >
          {weekly.map((v, i) => (
            <div
              key={i}
              className="h-4"
              style={{ background: `color-mix(in srgb, var(--accent) ${Math.round((v / max) * 100)}%, var(--surface-1))` }}
            />
          ))}
        </div>
        <div aria-hidden="true" />
        <p aria-hidden="true" className="text-center">
          {HOW.axisHours}
        </p>
      </div>
      <details className="mt-2">
        <summary className="cursor-pointer text-link underline">{HOW.tableToggle}</summary>
        <div className="mt-2 overflow-x-auto" role="region" aria-label={HOW.tableCaption} tabIndex={0}>
          <table className="w-full text-left text-xs tabular-nums">
            <caption className="sr-only">{HOW.tableCaption}</caption>
            <thead className="text-secondary">
              <tr>
                <th scope="col" className="py-1 pr-2 font-medium">
                  <span className="sr-only">{HOW.hourHeader}</span>
                </th>
                {Array.from({ length: 24 }, (_, h) => (
                  <th key={h} scope="col" className="px-1 py-1 font-medium">
                    {hourLabel(h).slice(0, 2)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {DAYS.map((day, d) => (
                <tr key={day} className="border-t border-border">
                  <th scope="row" className="py-1 pr-2 font-medium">
                    {day}
                  </th>
                  {weekly.slice(d * 24, d * 24 + 24).map((v, h) => (
                    <td key={h} className="px-1 py-1">
                      {Math.round(v * 100)}%
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </div>
  )
}
