import { useQuery } from '@tanstack/react-query'
import { Navigate } from '@tanstack/react-router'
import type { ReactNode } from 'react'

import { useApi } from '../../app/context'
import type { DataGroup, DataLocationRow, LinesCost, PlannerEstimate, PlannerLocation, RegionPlanner, RuleText } from '../../api/types'
import { Alert, Card, cx } from '../../components/ui'
import { dayWords, showMoney, type Shown } from '../../lib/money'
import { useWorkspace } from '../Workspace'

// PRD v2 LOC and stage 6a (ADR-035): where the AWS bill says the data is stored, and what the same
// usage would cost at list price in Cape Town, the Lagos Local Zone and Europe. Every figure,
// status and sentence of fact comes from the API; this page lays them out and never converts,
// rounds or adds up money.

/**
 * One neutral style for every place (review #227 item 6): the words are the API's ("In Nigeria",
 * "Outside Nigeria and Kenya", "Couldn't tell"), and no colour says good or bad, since where data
 * may be depends on rules this page does not judge.
 */
export const FLAG_STYLE = 'border border-border bg-surface-2 text-primary'
export const NOT_REVIEWED = 'Rule text not yet reviewed'

const lines = (n: number) => (n === 1 ? '1 line' : `${n} lines`)
const period = (first: string | null, last: string | null) => (first && last ? `${dayWords(first)} to ${dayWords(last)}` : '')

/** "2 lines, ₦9.00 now", or no total when a line has no list cost on the bill (never 0). */
export function linesCost(c: LinesCost, show: (s: Shown | null) => string): string {
  if (c.amount) return `${lines(c.lines)}, ${show(c.amount)} now`
  if (c.unlistedLines > 0) return `${lines(c.lines)}, no total: ${c.unlistedLines} ${c.unlistedLines === 1 ? 'has' : 'have'} no list cost on your bill`
  return lines(c.lines)
}

function Table({ label, head, children }: { label: string; head: string[]; children: ReactNode }) {
  return (
    <div className="overflow-x-auto" role="region" aria-label={label} tabIndex={0}>
      <table className="w-full text-left text-sm">
        <caption className="sr-only">{label}</caption>
        <thead className="text-secondary">
          <tr>
            {head.map((h, i) => (
              <th key={h} scope="col" className={cx('pb-2 pr-3 font-medium', i > 0 && 'whitespace-nowrap')}>
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="align-top">{children}</tbody>
      </table>
    </div>
  )
}

function DataRow({ row }: { row: DataLocationRow }) {
  return (
    <tr className="border-t border-border">
      <th scope="row" className="py-2 pr-3 font-medium">
        {row.service} <span className="font-normal text-secondary">({row.kind})</span>
        <p className="break-all text-xs font-normal text-secondary">
          Account {row.accountId}: {row.billRows} bill rows, {period(row.firstDay, row.lastDay)}; {row.usageTypes.join(', ')}
        </p>
        {row.resources === null ? (
          <p className="text-xs font-normal text-secondary">The bill names no resource for these lines.</p>
        ) : (
          <details className="text-xs font-normal text-secondary">
            <summary>{row.resources === 1 ? '1 resource' : `${row.resources} resources`}</summary>
            <ul className="break-all">
              {row.resourceIds.map((id) => (
                <li key={id}>{id}</li>
              ))}
            </ul>
          </details>
        )}
      </th>
      <td className="py-2 pr-3">{row.place ? `${row.place.name}, ${row.place.country}` : 'No Region on the bill, or one AWS does not list'}</td>
      <td className="py-2">
        <span className={cx('inline-flex rounded-full px-2.5 py-0.5 text-xs font-medium', FLAG_STYLE)}>{row.flag}</span>
      </td>
    </tr>
  )
}

function Rule({ rule }: { rule: RuleText }) {
  return (
    <li className="flex flex-col gap-0.5">
      {rule.reviewed && rule.url ? (
        <a href={rule.url} className="font-medium underline" rel="noreferrer" target="_blank">
          {rule.title}
        </a>
      ) : (
        <span className="font-medium">{rule.title}</span>
      )}
      <span className="text-secondary">
        {rule.publisher}. {rule.reviewed && rule.readOn ? `Read ${dayWords(rule.readOn)}: ${rule.says}` : NOT_REVIEWED}
      </span>
    </li>
  )
}

function Group({ group }: { group: DataGroup }) {
  return (
    <section className="flex flex-col gap-2" aria-labelledby={`group-${group.key}`}>
      <h3 id={`group-${group.key}`} className="font-semibold">
        {group.label}
      </h3>
      <Table label={`${group.label} by location`} head={['Service', 'Location', 'Where']}>
        {group.rows.map((r) => (
          <DataRow key={`${r.accountId}|${r.service}|${r.regionId ?? ''}`} row={r} />
        ))}
      </Table>
    </section>
  )
}

function DataMapSection({ tenantId }: { tenantId: string }) {
  const api = useApi()
  const map = useQuery({ queryKey: ['location-map', tenantId], queryFn: () => api.getDataMap(tenantId) })
  if (map.isPending) return <p className="text-sm text-secondary">Loading…</p>
  if (map.isError) return <Alert tone="error">Couldn&apos;t load where your data is. Try again later.</Alert>
  const m = map.data
  return (
    <Card className="flex flex-col gap-4">
      <h2 className="text-lg font-semibold">Where your data is</h2>
      <Alert tone="info">{m.notice}</Alert>
      {m.groups.length === 0 ? (
        <p className="text-sm text-secondary">No storage, databases, logs or backups on your AWS bills in the last 30 days with data.</p>
      ) : (
        <>
          <p className="text-sm">
            From your AWS bills, {period(m.firstDay, m.lastDay)}: {m.inside} in Nigeria or Kenya, {m.outside} outside Nigeria and
            Kenya, {m.couldntTell} we couldn&apos;t tell.
          </p>
          {m.groups.map((g) => (
            <Group key={g.key} group={g} />
          ))}
        </>
      )}
      <h3 className="font-semibold">Rule texts</h3>
      <ul className="flex flex-col gap-3 text-sm">
        {m.rules.map((r) => (
          <Rule key={r.key} rule={r} />
        ))}
      </ul>
    </Card>
  )
}

function Place({ loc, show }: { loc: PlannerLocation; show: (s: Shown | null) => string }) {
  const p = loc.place
  const figures: [string, string][] = [
    ['Now', show(loc.now)],
    ['There', show(loc.estimated)],
    ['Difference', show(loc.difference)],
    ["Couldn't price", linesCost(loc.couldntPrice, show)],
  ]
  const elsewhere = loc.elsewhere.map((e) => `, of which ${lines(e.lines)} ${e.lines === 1 ? 'runs' : 'run'} in ${e.place.name}, ${e.place.country}`)
  return (
    <section className="flex flex-col gap-2 rounded-md border border-border p-4" aria-labelledby={`place-${p.code}`}>
      <h3 id={`place-${p.code}`} className="font-semibold">
        {p.name}
      </h3>
      <p className="text-xs text-secondary">
        {p.kind === 'local_zone' ? `Local Zone of ${p.parentName ?? p.parent}` : 'AWS Region'} ({p.code}), {p.country}. {loc.why}
      </p>
      {loc.whySources.length > 0 && (
        <p className="text-xs text-secondary">
          Sources:{' '}
          {loc.whySources.map((s, i) => (
            <span key={s.url}>
              {i > 0 && '; '}
              <a href={s.url} className="underline" rel="noreferrer" target="_blank">
                {s.title}
              </a>{' '}
              (read {dayWords(s.readOn)})
            </span>
          ))}
        </p>
      )}
      <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-sm">
        {figures.map(([k, v]) => (
          <div key={k} className="contents">
            <dt className="text-secondary">{k}</dt>
            <dd className="text-right font-medium">{v}</dd>
          </div>
        ))}
      </dl>
      <p className="text-xs text-secondary">
        Priced: {lines(loc.pricedLines)}
        {elsewhere.join('')}.
      </p>
    </section>
  )
}

function Estimate({ e, show, name }: { e: PlannerEstimate; show: (s: Shown | null) => string; name: (code: string) => string }) {
  if (e.amount === null) return <span className="text-secondary">Couldn&apos;t price: {e.reason}</span>
  return (
    <>
      {show(e.amount)}
      {e.pricedIn && e.pricedIn !== e.location && <span className="block text-xs text-secondary">in {name(e.pricedIn)}</span>}
    </>
  )
}

function PlannerSection({ tenantId, currency }: { tenantId: string; currency: string }) {
  const api = useApi()
  const plan = useQuery({ queryKey: ['location-planner', tenantId, currency], queryFn: () => api.getRegionPlanner(tenantId) })
  if (plan.isPending) return <p className="text-sm text-secondary">Loading…</p>
  if (plan.isError) return <Alert tone="error">Couldn&apos;t load the region planner. Try again later.</Alert>
  const p: RegionPlanner = plan.data
  const show = (s: Shown | null) => (s ? showMoney(s, currency) : '—')
  const names = Object.fromEntries(p.locations.map((l) => [l.place.code, l.place.name]))
  const name = (code: string) => names[code] ?? code
  const heads = p.locations.map((l) => l.place.name)
  return (
    <Card className="flex flex-col gap-4">
      <h2 className="text-lg font-semibold">Region planner</h2>
      <Alert tone="info">{p.notice}</Alert>
      <p className="text-sm text-secondary">
        {p.basis} {p.firstDay ? `Usage from ${period(p.firstDay, p.lastDay)}.` : 'No AWS usage on your bills yet.'}
      </p>
      {p.prices.text && <Alert tone="info">{p.prices.text}</Alert>}
      <div className="grid gap-3 lg:grid-cols-3">
        {p.locations.map((l) => (
          <Place key={l.place.code} loc={l} show={show} />
        ))}
      </div>
      {(p.notCompared.lines > 0 || p.noRegion.lines > 0) && (
        <p className="text-xs text-secondary">
          Not compared: {linesCost(p.notCompared, show)} with the smallest list cost; {linesCost(p.noRegion, show)} with no Region.
        </p>
      )}
      {p.services.length > 0 && (
        <Table label="Which services each location offers" head={['Service', ...heads]}>
          {p.services.map((s) => (
            <tr key={s.family} className="border-t border-border">
              <th scope="row" className="py-2 pr-3 font-medium">
                {s.label}
              </th>
              {s.cells.map((c) => (
                <td key={c.location} className="py-2 pr-3">
                  {c.text}
                  <span className="block text-xs text-secondary">{c.note}</span>
                </td>
              ))}
            </tr>
          ))}
        </Table>
      )}
      {p.lines.length > 0 && (
        <details>
          <summary className="cursor-pointer text-sm font-medium">Each line ({p.lines.length})</summary>
          <Table label="Each usage line at each location" head={['Line', 'Now', ...heads]}>
            {p.lines.map((ln) => (
              <tr key={`${ln.accountId}|${ln.usageType}|${ln.regionId}`} className="border-t border-border">
                <th scope="row" className="py-2 pr-3 font-medium">
                  {ln.service}
                  <span className="block break-all text-xs font-normal text-secondary">
                    {ln.usageType} in {ln.regionId}
                    {ln.quantity ? `, ${ln.quantity}${ln.unit ? ` ${ln.unit}` : ''}` : ''}
                  </span>
                </th>
                <td className="py-2 pr-3">{show(ln.now)}</td>
                {ln.estimates.map((e) => (
                  <td key={e.location} className="py-2 pr-3">
                    <Estimate e={e} show={show} name={name} />
                  </td>
                ))}
              </tr>
            ))}
          </Table>
        </details>
      )}
    </Card>
  )
}

/** The data-location page: hidden, and sends anyone to the Overview, while the deployment has it off. */
export function DataLocation() {
  const { me, tenantId, tenant } = useWorkspace()
  if (tenantId === null || tenant.isPending) return null
  if (tenant.data?.dataLocation !== true) return <Navigate to="/overview" />
  return (
    <div className="flex flex-col gap-6">
      <div>
        <h1 className="text-2xl font-semibold">Data location</h1>
        <p className="text-sm text-secondary">
          Where your AWS bills say your data is stored, and what the same usage would cost in Africa (Cape Town), the
          Lagos Local Zone and Europe.
        </p>
      </div>
      <DataMapSection tenantId={tenantId} />
      <PlannerSection tenantId={tenantId} currency={me?.currency ?? 'USD'} />
    </div>
  )
}
