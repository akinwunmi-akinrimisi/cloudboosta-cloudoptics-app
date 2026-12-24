import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { ArrowLeft } from 'lucide-react'
import { useEffect, useId, useRef, useState } from 'react'

import { adviceOff, groupGone, isCost, minorText, rangeTable, reportNotYet, type BuildRequest, type OptionDetail as Detail, type Range } from '../../api/deploy'
import { useApi } from '../../app/context'
import { Alert, Button, Card, cx } from '../../components/ui'
import { useWorkspace } from '../Workspace'
import { BreakEvenChart } from './BreakEvenChart'
import { withheld } from './OtherWays'
import { failed } from './useDeploy'
import { useDeployMoney } from './useDeployMoney'
import { buildRequestsKey, useBreakEven, useBuildRequests, useOptionDetail } from './useDeployScreens'
import {
  CONFIDENCE_TEXT,
  DEPLOY,
  EFFECT_MARK,
  EFFECT_TEXT,
  HOW,
  MOVE_STATUS,
  TUNE,
  deployProblem,
  effortText,
  paybackText,
  savingText,
  shortDay,
} from './words'
import { DETAIL, REPORT, VETO_OUTCOME } from './screenWords'

// Plan Task 33 (review I6): one option of "Other ways to run it", from getOptionDetail. An option
// still being checked by Cloudboosta, or turned down, answers 404 and shows nothing of itself
// (S47); each 404 says what is missing. "Ask
// Cloudboosta to build this" records one request (Task 28); the email it sends carries only a link
// (S48). Cloudoptics never changes anything in the customer's account.

export function OptionDetail({ groupId, workloadId, optionId, variant }: { groupId: string; workloadId: string; optionId: string; variant: string | null }) {
  const api = useApi()
  const { me, tenantId } = useWorkspace()
  const role = me?.memberships.find((m) => m.tenantId === tenantId)?.role
  const canWrite = role === 'admin' || role === 'member'
  const t = tenantId ?? ''
  // The same query as the application page's (GroupReview's groupKey), so it is one request.
  const group = useQuery({
    queryKey: ['map-application', tenantId, groupId],
    queryFn: () => api.getApplication(t, groupId),
    enabled: tenantId !== null,
  })
  const detail = useOptionDetail(t, groupId, workloadId, optionId, variant)
  if (tenantId === null) return null
  // The API answers 404 for a row Cloudboosta's review holds back; should one come with figures,
  // the page still shows none of it, only which state it is in (S47: the gate holds on the client too).
  const hidden = detail.data != null ? withheld(detail.data.row) : null
  return (
    <div className="flex min-w-0 flex-col gap-6">
      <Link to="/applications/$groupId" params={{ groupId }} className="inline-flex items-center gap-1 text-sm text-link underline">
        <ArrowLeft size={16} aria-hidden="true" /> {DETAIL.back(group.data?.name ?? '')}
      </Link>
      {detail.isLoading && <p className="text-sm text-secondary">{HOW.loading}</p>}
      {detail.error != null && !failed(detail) && <Alert tone="info">{missing(detail.error)}</Alert>}
      {hidden !== null && <Alert tone="info">{hidden}</Alert>}
      {failed(detail) && <Alert tone="error">{deployProblem(detail.error)}</Alert>}
      {detail.data && hidden === null && (
        <Body
          tenantId={tenantId}
          groupId={groupId}
          workloadId={workloadId}
          d={detail.data}
          variant={variant}
          canWrite={canWrite}
          connectionId={group.data?.connectionId ?? ''}
        />
      )}
    </div>
  )
}

/** What a 404 is missing, by the API's detail (PR #192 deploy_routes). */
function missing(error: unknown): string {
  if (reportNotYet(error)) return REPORT.notYet
  if (groupGone(error)) return DETAIL.groupGone
  if (adviceOff(error)) return DETAIL.adviceOff
  // "Option not found", "Workload not found": gone, or held back by the review.
  return DETAIL.notFound
}

function Body({
  tenantId,
  groupId,
  workloadId,
  d,
  variant,
  canWrite,
  connectionId,
}: {
  tenantId: string
  groupId: string
  workloadId: string
  d: Detail
  variant: string | null
  canWrite: boolean
  connectionId: string
}) {
  const r = d.row
  const { view, fx } = useDeployMoney(tenantId, connectionId)
  const curve = useBreakEven(tenantId, groupId, workloadId, r.optionId, variant)
  const one = (usd: string) => minorText(rangeTable([{ p10: usd, p50: usd, p90: usd }], null, view, fx).rows[0]!, 'p50')
  const ranged = (x: Range) => rangeTable([x], null, view, fx).rows[0]!
  const oneOff = r.oneOff ? ranged(r.oneOff) : null
  const saving = r.saving ? ranged(r.saving) : null
  return (
    <>
      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h1 className="text-2xl font-semibold break-words">{r.title}</h1>
          <span className={cx('rounded-full px-2.5 py-0.5 text-xs font-medium', r.status === 'recommended' ? 'bg-good-soft text-good-ink' : 'bg-surface-2 text-secondary')}>
            {MOVE_STATUS[r.status]}
          </span>
          {r.review === 'approved' && <span className="rounded-full bg-accent-soft px-2.5 py-0.5 text-xs font-medium text-primary">{DEPLOY.reviewed}</span>}
        </div>
        <p className="text-sm text-secondary">
          {d.moveId && DETAIL.moveLine(d.moveId)}
          {r.variant && ` · ${DETAIL.variantLine(r.variant)}`}
        </p>
        {r.reason && <p className="text-sm break-words">{r.reason}</p>}
      </div>

      <Card>
        <section aria-labelledby="option-cost" className="flex flex-col gap-1 text-sm">
          <h2 id="option-cost" className="mb-1 font-medium">
            {DETAIL.costTitle}
          </h2>
          {r.listMonthUsd !== null && <p>{DETAIL.listCost(one(r.listMonthUsd))}</p>}
          {r.effectiveMonthUsd !== null && <p>{DETAIL.effectiveCost(one(r.effectiveMonthUsd))}</p>}
          {saving && <p className="break-words">{isCost(saving) ? DETAIL.costsMore(savingText(saving)) : DETAIL.savingLine(savingText(saving))}</p>}
          {oneOff && <p className="break-words">{DETAIL.oneOff(DETAIL.oneOffRange(minorText(oneOff, 'p50'), minorText(oneOff, 'p10'), minorText(oneOff, 'p90')))}</p>}
          {r.effortDays && <p>{effortText(r.effortDays)}</p>}
          {r.payback && <p>{paybackText(r.payback)}</p>}
          {r.confidence && <p>{CONFIDENCE_TEXT[r.confidence]}</p>}
          {d.stranded && (
            <div className="mt-2">
              <h3 className="font-medium">{DETAIL.strandedTitle}</h3>
              <p className="break-words">{DETAIL.stranded(one(d.stranded.monthUsd), one(d.stranded.totalUsd))}</p>
            </div>
          )}
        </section>
      </Card>

      <Card>
        <section aria-labelledby="option-chart" className="flex min-w-0 flex-col gap-2">
          <h2 id="option-chart" className="font-medium">
            {DETAIL.chartTitle}
          </h2>
          {curve.isLoading && <p className="text-sm text-secondary">{HOW.loading}</p>}
          {curve.error != null && <p className="text-sm text-secondary">{failed(curve) ? deployProblem(curve.error) : DETAIL.notComputed}</p>}
          {curve.data && <BreakEvenChart data={curve.data} option={r.title} mode={view} fx={fx} />}
        </section>
      </Card>

      <Card>
        <section aria-labelledby="option-plan" className="flex min-w-0 flex-col gap-4 text-sm">
          <h2 id="option-plan" className="font-medium">
            {TUNE.stepsTitle}
          </h2>
          {d.beforeYouMove.length > 0 && (
            <div>
              <h3 className="font-medium">{TUNE.beforeTitle}</h3>
              <ul className="list-disc pl-5">
                {d.beforeYouMove.map((b) => (
                  <li key={b} className="break-words">
                    {b}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {d.vetoes.length > 0 && (
            <div>
              <h3 className="font-medium">{DETAIL.checksTitle}</h3>
              <ul className="list-disc pl-5">
                {d.vetoes.map((v) => (
                  <li key={v.vetoId} className="break-words">
                    <span className="font-medium">{VETO_OUTCOME[v.outcome] ?? v.outcome}</span>: {v.reason}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {d.pillars.length > 0 && (
            <div className="overflow-x-auto" role="region" aria-label={`${TUNE.pillarsTitle}: ${r.title}`} tabIndex={0}>
              <table aria-label={TUNE.pillarsTitle} className="w-full text-left">
                <thead className="text-secondary">
                  <tr>
                    <th scope="col" className="py-1 pr-3 font-medium">
                      {TUNE.pillarHeader}
                    </th>
                    <th scope="col" className="py-1 pr-3 font-medium">
                      {TUNE.effectHeader}
                    </th>
                    <th scope="col" className="py-1 font-medium">
                      {TUNE.reasonHeader}
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {d.pillars.map((p) => (
                    <tr key={p.pillar} className="border-t border-border align-top">
                      <th scope="row" className="py-1 pr-3 font-normal">
                        {p.pillar}
                      </th>
                      <td className="py-1 pr-3">
                        <span aria-hidden="true">{EFFECT_MARK[p.effect]} </span>
                        {EFFECT_TEXT[p.effect]}
                      </td>
                      <td className="py-1 break-words">{p.reason}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {d.waIds.length > 0 && (
            <p className="break-words">
              {TUNE.waTitle}:{' '}
              {d.waIds.map((w, i) => (
                <span key={w.id}>
                  {i > 0 && ', '}
                  <a href={w.url} className="text-link underline" target="_blank" rel="noreferrer">
                    {w.id}
                  </a>
                </span>
              ))}
            </p>
          )}
          {d.steps.length > 0 && (
            <ol aria-label={TUNE.stepsTitle} className="list-decimal pl-5">
              {d.steps.map((s) => (
                <li key={s} className="break-words">
                  {s}
                </li>
              ))}
            </ol>
          )}
          {d.iac !== null && <Template iac={d.iac} title={r.title} />}
          {d.rollback.length > 0 && (
            <div>
              <h3 className="font-medium">{TUNE.rollbackTitle}</h3>
              <ul className="list-disc pl-5">
                {d.rollback.map((s) => (
                  <li key={s} className="break-words">
                    {s}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {d.migration && (
            <div>
              <h3 className="font-medium">{DETAIL.migrationTitle}</h3>
              <p>{effortText(d.migration.effortDays)}</p>
              <p>{DETAIL.dualRun(d.migration.dualRunDays[0], d.migration.dualRunDays[1])}</p>
            </div>
          )}
          {d.sources.length > 0 && (
            <div>
              <h3 className="font-medium">{TUNE.sourcesTitle}</h3>
              <ul className="list-disc pl-5">
                {d.sources.map((s) => (
                  <li key={s.url + s.title} className="break-words">
                    <a href={s.url} className="text-link underline" target="_blank" rel="noreferrer">
                      {s.title}
                    </a>{' '}
                    <span className="text-secondary">{TUNE.readOn(shortDay(s.readOn))}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </section>
      </Card>

      <Paths tenantId={tenantId} groupId={groupId} workloadId={workloadId} itemId={r.itemId} canWrite={canWrite} />
    </>
  )
}

function Template({ iac, title }: { iac: string; title: string }) {
  const [copied, setCopied] = useState<'yes' | 'failed' | null>(null)
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => () => clearTimeout(timer.current), [])
  const copy = async () => {
    clearTimeout(timer.current)
    try {
      await navigator.clipboard.writeText(iac)
      setCopied('yes')
    } catch {
      setCopied('failed')
    }
    timer.current = setTimeout(() => setCopied(null), 4000)
  }
  return (
    <div className="min-w-0">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-medium">{TUNE.iacTitle}</h3>
        <Button variant="secondary" className="h-8" aria-label={`${TUNE.copy} ${TUNE.iacTitle}: ${title}`} onClick={() => void copy()} data-print-hide="">
          {TUNE.copy}
        </Button>
      </div>
      <pre className="mt-1 max-w-full overflow-x-auto rounded-sm bg-code p-3 text-xs text-code-text" tabIndex={0}>
        {iac}
      </pre>
      <p aria-live="polite" className="min-h-5 text-secondary">
        {copied === 'yes' ? TUNE.copied : copied === 'failed' ? TUNE.copyFailed : ''}
      </p>
    </div>
  )
}

/** The newest request for this item, if any. */
function latest(requests: BuildRequest[] | undefined, workloadId: string, itemId: string): BuildRequest | null {
  const mine = (requests ?? []).filter((b) => b.workloadId === workloadId && b.itemId === itemId)
  return mine.sort((a, b) => b.requestedAt.localeCompare(a.requestedAt))[0] ?? null
}

function Paths({ tenantId, groupId, workloadId, itemId, canWrite }: { tenantId: string; groupId: string; workloadId: string; itemId: string; canWrite: boolean }) {
  const api = useApi()
  const qc = useQueryClient()
  const whyId = useId()
  const requests = useBuildRequests(tenantId, groupId)
  const sent = useRef<HTMLParagraphElement>(null)
  const ask = useMutation({
    mutationFn: () => api.requestBuild(tenantId, groupId, workloadId, itemId),
    onSuccess: (made) => {
      qc.setQueryData<BuildRequest[]>(buildRequestsKey(tenantId, groupId), (old) => [...(old ?? []).filter((b) => b.id !== made.id), made])
    },
  })
  // The button goes once the request is recorded: focus moves to the line that says so (WCAG 2.4.3).
  useEffect(() => {
    if (ask.isSuccess) sent.current?.focus()
  }, [ask.isSuccess])
  const asked = latest(requests.data, workloadId, itemId)
  return (
    <Card>
      <section aria-labelledby="option-paths" className="flex flex-col gap-3 text-sm">
        <h2 id="option-paths" className="font-medium">
          {DETAIL.pathsTitle}
        </h2>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <div className="rounded-sm border border-border p-4">
            <h3 className="font-medium">{DEPLOY.advisory}</h3>
            <p className="mt-1 text-secondary">{DETAIL.advisoryNote}</p>
          </div>
          <div className="rounded-sm border border-border p-4">
            <h3 className="font-medium">{DEPLOY.askToBuild}</h3>
            <p className="mt-1 text-secondary">{DEPLOY.askToBuildNote}</p>
            <div className="mt-3 flex flex-col gap-1">
              {asked?.changed ? (
                <p className="font-medium">{DEPLOY.changedAfterAsking}</p>
              ) : asked ? (
                <p className="font-medium">{DETAIL.askedOn(shortDay(asked.requestedAt))}</p>
              ) : (
                requests.isSuccess && (
                  <>
                    <div>
                      <Button
                        variant="secondary"
                        disabled={!canWrite || ask.isPending}
                        aria-describedby={canWrite ? undefined : whyId}
                        onClick={() => ask.mutate()}
                        data-print-hide=""
                      >
                        {DEPLOY.askToBuild}
                      </Button>
                    </div>
                    {!canWrite && (
                      <p id={whyId} className="text-xs text-secondary">
                        {DETAIL.viewerCannotAsk}
                      </p>
                    )}
                  </>
                )
              )}
              <p ref={sent} tabIndex={-1} aria-live="polite" className="min-h-5 text-xs text-secondary">
                {ask.isSuccess ? DETAIL.askSent : ''}
              </p>
              {/* Without the list we can't tell whether it was asked already: say so, not nothing. */}
              {requests.error && <Alert tone="error">{deployProblem(requests.error)}</Alert>}
              {ask.error && <Alert tone="error">{deployProblem(ask.error)}</Alert>}
            </div>
          </div>
        </div>
      </section>
    </Card>
  )
}
