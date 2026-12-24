import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { ArrowLeft, ExternalLink } from 'lucide-react'
import { useEffect, useId, useRef, useState, type ReactNode } from 'react'

import type { CouldntSee } from '../../api/costmap'
import { groupGone, rangeTable, type LegendRow, type MovesView, type OptionRow, type OptionsView, type ReportCouldntSee, type ReportView } from '../../api/deploy'
import { useApi } from '../../app/context'
import { Alert, Button, Card } from '../../components/ui'
import type { CurrencyMode, FxRate } from '../../lib/currency'
import { useWorkspace } from '../Workspace'
import { BreakEvenChart } from './BreakEvenChart'
import { OptionsGrid, isWithheld, sortOptions } from './OtherWays'
import { failed, movesKey, useMoves } from './useDeploy'
import { useDeployMoney } from './useDeployMoney'
import { breakEvenKey, optionsKey, reportKey, useBreakEven, useDeployReport, useOptions } from './useDeployScreens'
import { COMPUTE_OPTIMIZER_URL, COULDNT_SEE_LINK, DEPLOY, FIX_TEXT, HOW, deployProblem, rangeCells, savingText, shortDay } from './words'
import { REPORT, missing, plainWording } from './screenWords'
import './report.print.css'

// Plan Task 34 (ADR-023 §10.6 as built, X4): the report of one application, in this order:
// Summary; How it runs; Tune what you have; Other ways to run it; What we couldn't see; Appendix.
// The wording is the Task 27 ReportView's six sections (PR #192): the summary and each why:
// paragraph are Claude's when `narrativeSource` says "llm", everything else is our template. What
// we couldn't see is the report's rows, each matched to the application's own line by its stable
// key; the legend is the range line, then one line per label and the name it stands for. The
// figures come from the moves, options and break-even routes of the same report, through
// `rangeTable` (S44). An option still being checked by Cloudboosta: the API's being-checked line
// in place of its why, and its row shows no number (S47). Diagrams are a link. "Print or save as
// PDF" uses the browser; report.print.css lays it out. Each read takes the latest report, so a new
// one can land between them: the page shows one report or says it just updated, never a mix.

export function Report({ groupId }: { groupId: string }) {
  const api = useApi()
  const qc = useQueryClient()
  const { tenantId } = useWorkspace()
  const t = tenantId ?? ''
  // The same query as the application page's (GroupReview's groupKey), so it is one request.
  const group = useQuery({
    queryKey: ['map-application', tenantId, groupId],
    queryFn: () => api.getApplication(t, groupId),
    enabled: tenantId !== null,
  })
  const report = useDeployReport(t, groupId)
  const moves = useMoves(t, groupId)
  const options = useOptions(t, groupId)
  const { view, fx } = useDeployMoney(t, group.data?.connectionId ?? '')
  // Two report ids among the reads: read all four again once (break-even has no id of its own).
  const mixed = new Set([report.data, moves.data, options.data].flatMap((d) => (d ? [d.reportId] : []))).size > 1
  const asked = useRef(false)
  const [reread, setReread] = useState(false)
  useEffect(() => {
    if (!mixed || asked.current) return
    asked.current = true
    const keys = [reportKey(t, groupId), movesKey(t, groupId), optionsKey(t, groupId), breakEvenKey(t, groupId)]
    void Promise.all(keys.map((queryKey) => qc.invalidateQueries({ queryKey }))).then(() => setReread(true))
  }, [mixed, qc, t, groupId])
  if (tenantId === null) return null
  const name = group.data?.name ?? ''
  const again = mixed && (!reread || report.isFetching || moves.isFetching || options.isFetching)
  const reading = report.isLoading || group.isLoading || moves.isLoading || options.isLoading || again
  // A 404 says what is missing: no report yet, the application, or deployment advice (PR #192).
  const lack = report.error != null && !failed(report) ? missing(report.error, REPORT.notYet) : null
  return (
    <div className="flex min-w-0 flex-col gap-6">
      <div data-print-hide="">
        <Link to="/applications/$groupId" params={{ groupId }} className="inline-flex items-center gap-1 text-sm text-link underline">
          <ArrowLeft size={16} aria-hidden="true" /> {REPORT.back(name)}
        </Link>
      </div>
      {reading && <p className="text-sm text-secondary">{HOW.loading}</p>}
      {lack !== null && (
        <Alert tone="info">
          <p className="font-medium">{lack}</p>
          {lack === REPORT.notYet && <p>{REPORT.none}</p>}
        </Alert>
      )}
      {failed(report) && <Alert tone="error">{deployProblem(report.error)}</Alert>}
      {group.error != null && !groupGone(report.error) && <Alert tone="error">{missing(group.error, deployProblem(group.error))}</Alert>}
      {mixed && !again && <Alert tone="info">{REPORT.mixed}</Alert>}
      {report.data && group.data && !reading && !mixed && (
        <Body
          tenantId={tenantId}
          groupId={groupId}
          name={name}
          r={report.data}
          couldntSee={group.data.couldntSee}
          moves={moves.data ?? null}
          options={options.data ?? null}
          money={{ view, fx }}
        />
      )}
    </div>
  )
}

type Money = { view: CurrencyMode; fx: FxRate | null }

/** Simulated months per option (plan S50: N = 2,000, the same for every report). */
const SIMULATED_MONTHS = 2000

/** Who wrote a wording section (PR #192 `narrativeSource`). */
type WordingSource = ReportView['narrativeSource'][string]

/** The why: section ids a paragraph cites (its `[P-…]` evidence ids). */
function whyIds(text: string): string[] {
  return [...text.matchAll(/\[(P-[^\]\s]+)\]/g)].map((m) => `why:${m[1]}`)
}

function Body({
  tenantId,
  groupId,
  name,
  r,
  couldntSee,
  moves,
  options,
  money,
}: {
  tenantId: string
  groupId: string
  name: string
  r: ReportView
  couldntSee: CouldntSee[]
  moves: MovesView | null
  options: OptionsView | null
  money: Money
}) {
  const s = r.sections
  const source = (id: string): WordingSource => (r.narrativeSource[id] === 'llm' ? 'llm' : 'template')
  // A why: paragraph is Claude's when the section it cites is; the being-checked lines cite one
  // that is not in narrativeSource, so they read as ours.
  const paragraphSource = (text: string): WordingSource => (whyIds(text).some((id) => source(id) === 'llm') ? 'llm' : 'template')
  const others = s.otherWays.split(/\n{2,}/).filter((p) => p.trim() !== '')
  const claude = [
    ...(source('summary') === 'llm' ? [REPORT.summary] : []),
    ...(Object.entries(r.narrativeSource).some(([id, v]) => id.startsWith('why:') && v === 'llm') ? [REPORT.otherWays] : []),
  ]
  const gate = (options ?? moves)?.gate ?? null
  return (
    <article data-deploy-report="" className="flex min-w-0 flex-col gap-6">
      <div className="flex flex-col gap-2">
        <h1 className="text-2xl font-semibold break-words">{REPORT.title(name)}</h1>
        <p className="text-sm text-secondary">{REPORT.created(shortDay(r.createdAt))}</p>
        <div className="flex flex-wrap items-center gap-3" data-print-hide="">
          <Button variant="secondary" onClick={() => window.print()}>
            {REPORT.print}
          </Button>
          <Link to="/applications/$groupId/diagram" params={{ groupId }} className="text-sm text-link underline">
            {REPORT.seeDiagram}
          </Link>
        </div>
      </div>

      <Legend range={r.rangeLegend} rows={r.legend} />

      <Section title={REPORT.summary} note={r.wordingNote}>
        <p className="break-words">{plainWording(s.summary)}</p>
        <WordingLine source={source('summary')} />
      </Section>

      <Section title={REPORT.howItRuns} note={r.wordingNote}>
        <p className="break-words">{plainWording(s.howItRuns)}</p>
        <WordingLine source="template" />
      </Section>

      <Section title={REPORT.tune} note={r.wordingNote}>
        {moves && <TuneTable moves={moves} money={money} />}
        <p className="break-words">{plainWording(s.tune)}</p>
        <WordingLine source="template" />
      </Section>

      <Section title={REPORT.otherWays} note={r.wordingNote}>
        {options &&
          options.workloads
            .filter((w) => w.options.length > 0)
            .map((w) => (
              <div key={w.workloadId} className="flex min-w-0 flex-col gap-3">
                <OtherTable groupId={groupId} workloadId={w.workloadId} label={w.label} rows={w.options} money={money} />
                {/* The chart of each recommendation the customer can see (never one being checked). */}
                {w.options
                  .filter((o) => o.status === 'recommended' && !isWithheld(o))
                  .map((o) => (
                    <ReportChart key={o.itemId} tenantId={tenantId} groupId={groupId} workloadId={w.workloadId} row={o} money={money} />
                  ))}
              </div>
            ))}
        {/* By place: two rejected variants of one option have the same line. */}
        {others.map((p, i) => (
          <div key={i} data-report-item="" className="flex min-w-0 flex-col gap-1">
            <p className="break-words">{plainWording(p)}</p>
            <WordingLine source={paragraphSource(p)} />
          </div>
        ))}
      </Section>

      <Section title={REPORT.couldntSee} note={r.wordingNote}>
        {/* The rows with their keys; with none, the section's own line ("We could see everything…"). */}
        {r.couldntSee.length === 0 ? (
          <p className="break-words">{plainWording(s.couldntSee)}</p>
        ) : (
          <ul aria-label={REPORT.couldntSee} className="flex flex-col gap-2">
            {linesFor(r.couldntSee, couldntSee).map((line, i) => {
              const row = r.couldntSee[i]!
              return (
                <li key={`${row.key}:${i}`} className="break-words">
                  {line ? <span className="font-medium">{row.item}</span> : row.item}
                  {line && (
                    <span className="block text-secondary">
                      {REPORT.howToSeeMore}: {line.detail}
                      <SeeMoreLink line={line} groupId={groupId} />
                    </span>
                  )}
                </li>
              )
            })}
          </ul>
        )}
        <WordingLine source="template" />
      </Section>

      <Section title={REPORT.appendix} note={r.wordingNote}>
        <div className="flex flex-col gap-2">
          {gate && <p className="break-words">{gate.message}</p>}
          {s.appendix.trim() !== '' && <p className="break-words">{plainWording(s.appendix)}</p>}
          <p>{REPORT.simulated(SIMULATED_MONTHS)}</p>
          <p>{REPORT.seedRule}</p>
          {r.modelId && <p>{REPORT.model(r.modelId)}</p>}
          <p className="break-words">{claude.length > 0 ? REPORT.claudeWrote(claude.join(', ')) : REPORT.claudeWroteNone}</p>
          <p className="font-medium">{REPORT.advisory}</p>
        </div>
        <WordingLine source="template" />
      </Section>
    </article>
  )
}

/**
 * The application's own line for each report row, which knows where the fix is: by the row's
 * stable key (ADR-024 §11) and its text first, then by key alone (the map may word it differently,
 * "couldn't check yet"). A key can have two lines (ecs_schedules and its old-ARN line), so each
 * line is used once.
 */
function linesFor(rows: ReportCouldntSee[], lines: CouldntSee[]): (CouldntSee | undefined)[] {
  const free = [...lines]
  const take = (ok: (c: CouldntSee) => boolean) => {
    const i = free.findIndex(ok)
    return i < 0 ? undefined : free.splice(i, 1)[0]
  }
  const exact = rows.map((row) => take((c) => c.key === row.key && c.item === row.item))
  return rows.map((row, i) => exact[i] ?? take((c) => c.key === row.key))
}

/** A report section; the report's wordingNote, when there is one, closes each (plan Task 34). */
function Section({ title, note, children }: { title: string; note: string | null; children: ReactNode }) {
  const id = useId()
  return (
    <Card>
      <section role="region" aria-labelledby={id} className="flex min-w-0 flex-col gap-3 text-sm">
        <h2 id={id} className="text-base font-semibold">
          {title}
        </h2>
        {children}
        {note && <p className="text-xs text-secondary">{note}</p>}
      </section>
    </Card>
  )
}

function WordingLine({ source }: { source: WordingSource }) {
  return (
    <p data-testid="wording-source" className="text-xs text-secondary">
      {source === 'llm' ? REPORT.wordingClaude : REPORT.wordingPlain}
    </p>
  )
}

/**
 * How to read a range, then one line per label when names were kept from Claude (X2): the API's
 * rows of label and name (PR #192), so a name with ". " in it is still one name. With real names
 * on there are no rows, and the range line stands alone.
 */
function Legend({ range, rows }: { range: string; rows: LegendRow[] }) {
  const id = useId()
  if (range.trim() === '' && rows.length === 0) return null
  return (
    <Card>
      <section role="region" aria-labelledby={id} className="flex flex-col gap-2 text-sm">
        <h2 id={id} className="text-base font-semibold">
          {REPORT.legendTitle}
        </h2>
        {range.trim() !== '' && <p className="break-words">{range}</p>}
        {rows.length > 0 && (
          <ul className="flex flex-col gap-1">
            {rows.map((row) => (
              <li key={row.label} className="break-words">
                {REPORT.legendLine(row.label, row.name)}
              </li>
            ))}
          </ul>
        )}
      </section>
    </Card>
  )
}

function TuneTable({ moves, money }: { moves: MovesView; money: Money }) {
  const id = useId()
  const all = moves.workloads.flatMap((w) => w.moves.map((m) => ({ w, m }))).filter((x) => x.m.saving !== null)
  if (all.length === 0) return null
  const table = rangeTable(
    all.map((x) => x.m.saving!),
    moves.totals ? moves.totals.tuneSaving : null,
    money.view,
    money.fx,
  )
  const multiple = moves.workloads.length > 1
  return (
    <div>
      <div className="overflow-x-auto" role="region" aria-label={DEPLOY.savingTableName} tabIndex={0}>
        <table aria-labelledby={id} className="w-full text-left text-sm">
          <caption id={id} className="sr-only">
            {DEPLOY.savingTableCaption}
          </caption>
          <thead className="text-secondary">
            <tr>
              <th scope="col" className="py-2 pr-3 font-medium">
                {DEPLOY.colMove}
              </th>
              <th scope="col" className="py-2 pr-3 font-medium">
                {DEPLOY.colLow}
              </th>
              <th scope="col" className="py-2 pr-3 font-medium">
                {DEPLOY.colLikely}
              </th>
              <th scope="col" className="py-2 font-medium">
                {DEPLOY.colHigh}
              </th>
            </tr>
          </thead>
          <tbody>
            {all.map((x, i) => {
              const [lo, mid, hi] = rangeCells(table.rows[i]!)
              return (
                <tr key={x.w.workloadId + x.m.moveId} className="border-t border-border align-top">
                  <th scope="row" className="py-2 pr-3 font-normal break-words">
                    {multiple ? `${x.m.title} (${x.w.label})` : x.m.title}
                    {x.m.status !== 'recommended' && <span className="block text-xs text-secondary">({DEPLOY.notInTotalShort})</span>}
                  </th>
                  <td className="py-2 pr-3 tabular-nums break-words">{lo}</td>
                  <td className="py-2 pr-3 tabular-nums break-words">{mid}</td>
                  <td className="py-2 tabular-nums break-words">{hi}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      {table.total && <p className="mt-3 rounded-sm bg-surface-2 p-3 font-medium break-words">{DEPLOY.totalLine(savingText(table.total))}</p>}
    </div>
  )
}

function OtherTable({ groupId, workloadId, label, rows, money }: { groupId: string; workloadId: string; label: string; rows: OptionRow[]; money: Money }) {
  const captionId = useId()
  const sorted = sortOptions(rows)
  const shown = sorted.filter((r) => r.saving !== null && !isWithheld(r))
  const savings = rangeTable(
    shown.map((r) => r.saving!),
    null,
    money.view,
    money.fx,
  ).rows
  const costs = rangeTable(
    sorted.map((r) => {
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
      rows={sorted.map((r, i) => ({
        r,
        cost: r.effectiveMonthUsd === null || isWithheld(r) ? null : costs[i]!,
        saving: shown.includes(r) ? savings[shown.indexOf(r)]! : null,
        crossedOn: null,
      }))}
      groupId={groupId}
      workloadId={workloadId}
      hasDayRate
      linked={false}
    />
  )
}

function ReportChart({ tenantId, groupId, workloadId, row, money }: { tenantId: string; groupId: string; workloadId: string; row: OptionRow; money: Money }) {
  const curve = useBreakEven(tenantId, groupId, workloadId, row.optionId, row.variant)
  if (!curve.data) return null
  return <BreakEvenChart data={curve.data} option={row.title} mode={money.view} fx={money.fx} />
}

// "How to let us see more": where the fix is. Template updates and the read limit are on each
// connection's card (Settings, Connections); question 5 is on the application's page.
const UPDATE_KEYS = new Set(['scaling_settings', 'ecs_schedules', 'lmi_limits', 'startup_time'])

function SeeMoreLink({ line, groupId }: { line: CouldntSee; groupId: string }) {
  if (line.key === 'replaceable') {
    return (
      <>
        {' '}
        <Link to="/applications/$groupId" params={{ groupId }} hash="four-questions" className="text-link underline">
          {REPORT.answerQ5}
        </Link>
      </>
    )
  }
  if (line.link === 'compute_optimizer') {
    return (
      <>
        {' '}
        <a href={COMPUTE_OPTIMIZER_URL} target="_blank" rel="noopener noreferrer" className="text-link underline">
          {COULDNT_SEE_LINK.computeOptimizer} <ExternalLink size={12} aria-hidden="true" className="inline align-baseline" />
          <span className="sr-only">{COULDNT_SEE_LINK.newTab}</span>
        </a>
      </>
    )
  }
  const label =
    line.link === 'cw_limit' ? FIX_TEXT.raise_limit : line.link === 'map_role' && UPDATE_KEYS.has(line.key ?? '') ? FIX_TEXT.update_access : null
  if (!label) return null
  return (
    <>
      {' '}
      <Link to="/settings/connections" className="text-link underline">
        {label}
      </Link>
    </>
  )
}
