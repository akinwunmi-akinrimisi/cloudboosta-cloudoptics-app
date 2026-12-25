import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { lazy, Suspense, useEffect, useId, useState } from 'react'

import { useApi } from '../app/context'
import type {
  AuditEntry,
  Invite,
  Member,
  NotificationChoices,
  Role,
  RuleSettings,
  RuleSettingsView,
  Tenant,
} from '../api/types'
import { ApiError, RATE_FAR } from '../api/types'
import { Alert, Button, Card, Field } from '../components/ui'
import { DAY_RATE_CURRENCIES, type DayRateCurrency } from '../api/deploy'
import { DEPLOY } from './applications/words'
import { WORDING } from './applications/screenWords'
import { formatAmount, formatRate } from '../lib/money'
import { forgetShown } from '../lib/shownStore'
import { PROVIDER_LABEL, accountLabel, asProvider } from '../lib/providers'
import { RULES } from '../lib/rules'
import { DangerZone, DeletionHistory } from './DataDeletion'
import { SECTIONS, SettingsLayout, type SettingsSection } from './SettingsNav'
import { useWorkspace } from './Workspace'

// Only for workspaces with Jira on (4b-JIRA): its own chunk.
const JiraCard = lazy(() => import('./jira/Jira').then((m) => ({ default: m.JiraCard })))

// The currencies the API accepts for a workspace (identity SUPPORTED_CURRENCIES).
const CURRENCIES: Record<string, string> = {
  NGN: 'Nigerian naira',
  KES: 'Kenyan shilling',
  GHS: 'Ghanaian cedi',
  ZAR: 'South African rand',
  EGP: 'Egyptian pound',
  RWF: 'Rwandan franc',
  UGX: 'Ugandan shilling',
  TZS: 'Tanzanian shilling',
  GBP: 'British pound',
  EUR: 'Euro',
  USD: 'US dollar',
}

function timeZones(current: string): string[] {
  const all = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : []
  return all.includes(current) ? all : [current, ...all]
}

const selectClass = 'h-9 rounded-sm border border-border-strong bg-surface-1 px-2 text-sm'

/**
 * The currency the workspace's bills are paid in, and its time zone (PRD Epic E3; PRD v2 CUR
 * AC9). Admins only. What each person reads amounts in is their own choice, in the header.
 */
function WorkspaceSettings({ tenant }: { tenant: Tenant }) {
  const api = useApi()
  const qc = useQueryClient()
  const [saved, setSaved] = useState(false)
  const save = useMutation({
    mutationFn: (change: { paidInCurrency?: string; timeZone?: string }) => api.updateTenant(tenant.id, change),
    onSuccess: (updated) => {
      qc.setQueryData(['tenant', tenant.id], updated)
      void qc.invalidateQueries({ queryKey: ['fx-current', tenant.id] })
      void qc.invalidateQueries({ queryKey: ['fx-view', tenant.id] })
      void qc.invalidateQueries({ queryKey: ['rates-paid', tenant.id] })
      setSaved(true)
    },
  })
  return (
    <Card className="flex flex-col gap-4">
      <div>
        <h2 className="text-base font-semibold">Bills and time zone</h2>
        <p className="mt-1 text-sm text-secondary">
          The currency your cloud bills are paid in. Each person picks the currency they read amounts in (USD, NGN or
          GBP) at the top of the page. Dates and the daily cut-off use this time zone.
        </p>
      </div>
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Currency your bills are paid in</span>
          <select
            className={selectClass}
            value={tenant.paidInCurrency}
            disabled={save.isPending}
            onChange={(e) => save.mutate({ paidInCurrency: e.target.value })}
          >
            {Object.entries(CURRENCIES).map(([code, name]) => (
              <option key={code} value={code}>
                {name} ({code})
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Time zone</span>
          <select
            className={selectClass}
            value={tenant.timeZone}
            disabled={save.isPending}
            onChange={(e) => save.mutate({ timeZone: e.target.value })}
          >
            {timeZones(tenant.timeZone).map((tz) => (
              <option key={tz} value={tz}>
                {tz.replace(/_/g, ' ')}
              </option>
            ))}
          </select>
        </label>
      </div>
      {save.error && <Alert tone="error">Could not save. Try again.</Alert>}
      {saved && !save.isPending && !save.error && <p className="text-xs text-good-ink">Saved.</p>}
    </Card>
  )
}

/**
 * The report's wording settings (plan Tasks 26 and 34, X2): Claude drafts the wording from our
 * figures only when the admin turns it on, and sees real resource names only when the admin allows
 * it (both off by default). Admins change them; everyone else reads them.
 */
function WordingCard({ tenant, isAdmin }: { tenant: Tenant; isAdmin: boolean }) {
  const api = useApi()
  const qc = useQueryClient()
  const noteId = useId()
  const [saved, setSaved] = useState('')
  const on = tenant.narrativeEnabled === true
  const names = tenant.narrativeRealNames === true
  const save = useMutation({
    mutationFn: (change: { narrativeEnabled: boolean } | { narrativeRealNames: boolean }) => api.updateTenant(tenant.id, change),
    onSuccess: (updated) => {
      qc.setQueryData(['tenant', tenant.id], updated)
      void qc.invalidateQueries({ queryKey: ['audit-log', tenant.id] })
      setSaved(WORDING.saved)
    },
  })
  const box = 'mt-0.5 h-4 w-4 shrink-0 accent-[var(--accent)]'
  return (
    <Card className="flex flex-col gap-4">
      <section aria-labelledby="wording-title" className="flex flex-col gap-4 text-sm">
        <div>
          <h2 id="wording-title" className="text-base font-semibold">
            {WORDING.title}
          </h2>
          <p className="mt-1 text-secondary">{WORDING.intro}</p>
        </div>
        {isAdmin ? (
          <div className="flex flex-col gap-3">
            <label className="flex items-start gap-2">
              <input
                type="checkbox"
                className={box}
                checked={on}
                disabled={save.isPending}
                onChange={(e) => {
                  setSaved('')
                  save.mutate({ narrativeEnabled: e.target.checked })
                }}
              />
              <span className="font-medium">{WORDING.on}</span>
            </label>
            <div className="flex flex-col gap-1">
              <label className="flex items-start gap-2">
                <input
                  type="checkbox"
                  className={box}
                  checked={names}
                  disabled={!on || save.isPending}
                  aria-describedby={noteId}
                  onChange={(e) => {
                    setSaved('')
                    save.mutate({ narrativeRealNames: e.target.checked })
                  }}
                />
                <span className="font-medium">{WORDING.realNames}</span>
              </label>
              <p id={noteId} className="pl-6 text-secondary">
                {WORDING.realNamesNote}
                {!on && <span className="block">{WORDING.realNamesNeedsWording}</span>}
              </p>
            </div>
            <span aria-live="polite" className="text-xs text-good-ink">
              {saved}
            </span>
            {save.error && <Alert tone="error">{save.error instanceof ApiError ? save.error.message : DEPLOY.saveFailed}</Alert>}
          </div>
        ) : (
          <div className="flex flex-col gap-2">
            <p>
              <span className="font-medium">{WORDING.on}</span>: <span>{on ? WORDING.stateOn : WORDING.stateOff}</span>
            </p>
            <div>
              <p>
                <span className="font-medium">{WORDING.realNames}</span>: <span>{names ? WORDING.stateOn : WORDING.stateOff}</span>
              </p>
              <p className="text-secondary">{WORDING.realNamesNote}</p>
            </div>
            <p className="text-secondary">{WORDING.adminOnly}</p>
          </div>
        )}
      </section>
    </Card>
  )
}

/**
 * The team day rate (plan Task 20, Q11): what one engineer-day costs, so payback can be shown. There
 * is no default and nothing else uses it. Admins change it; everyone else reads it.
 */
function DayRateCard({ tenant, isAdmin }: { tenant: Tenant; isAdmin: boolean }) {
  const api = useApi()
  const qc = useQueryClient()
  const [amount, setAmount] = useState(tenant.engineerDayCost ?? '')
  const [currency, setCurrency] = useState<DayRateCurrency>(tenant.engineerDayCurrency ?? 'USD')
  const [saved, setSaved] = useState('')
  const set = tenant.engineerDayCost != null && tenant.engineerDayCurrency != null
  const save = useMutation({
    mutationFn: (change: { engineerDayCost: string | null; engineerDayCurrency: DayRateCurrency | null }) => api.updateTenant(tenant.id, change),
    onSuccess: (updated) => {
      qc.setQueryData(['tenant', tenant.id], updated)
      void qc.invalidateQueries({ queryKey: ['audit-log', tenant.id] })
      setAmount(updated.engineerDayCost ?? '')
      setCurrency(updated.engineerDayCurrency ?? 'USD')
      setSaved(updated.engineerDayCost == null ? DEPLOY.dayRateCleared : DEPLOY.dayRateSaved)
    },
  })
  const valid = Number(amount) > 0
  return (
    <Card className="flex flex-col gap-4">
      <section aria-labelledby="day-rate-title" className="flex flex-col gap-4">
        <div>
          <h2 id="day-rate-title" className="text-base font-semibold">
            {DEPLOY.dayRateTitle}
          </h2>
          <p className="mt-1 text-sm text-secondary">{DEPLOY.dayRateNote}</p>
        </div>
        {isAdmin ? (
          <form
            className="flex flex-col gap-3"
            onSubmit={(e) => {
              e.preventDefault()
              setSaved('')
              save.mutate({ engineerDayCost: amount.trim(), engineerDayCurrency: currency })
            }}
          >
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <Field
                label={DEPLOY.dayRateAmount}
                type="number"
                inputMode="decimal"
                min="0"
                step="any"
                value={amount}
                onChange={(e) => setAmount(e.target.value)}
                hint={set ? undefined : DEPLOY.dayRateNone}
              />
              <label className="flex flex-col gap-1 text-sm">
                <span className="font-medium">{DEPLOY.dayRateCurrency}</span>
                <select className={selectClass} value={currency} onChange={(e) => setCurrency(e.target.value as DayRateCurrency)}>
                  {DAY_RATE_CURRENCIES.map((c) => (
                    <option key={c} value={c}>
                      {c}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button type="submit" disabled={!valid || save.isPending}>
                {DEPLOY.dayRateSave}
              </Button>
              <Button
                variant="secondary"
                disabled={!set || save.isPending}
                onClick={() => {
                  setSaved('')
                  save.mutate({ engineerDayCost: null, engineerDayCurrency: null })
                }}
              >
                {DEPLOY.dayRateClear}
              </Button>
              <span aria-live="polite" className="text-xs text-good-ink">
                {saved}
              </span>
            </div>
            {!valid && amount !== '' && <p className="text-xs text-critical-ink">{DEPLOY.dayRateNeedAmount}</p>}
            {save.error && <Alert tone="error">{save.error instanceof ApiError ? save.error.message : DEPLOY.saveFailed}</Alert>}
          </form>
        ) : (
          <div className="text-sm">
            <p className="font-medium">
              {set ? formatAmount(String(tenant.engineerDayCost), tenant.engineerDayCurrency!) : DEPLOY.dayRateNone}
            </p>
            <p className="text-secondary">{DEPLOY.adminOnlyDayRate}</p>
          </div>
        )}
      </section>
    </Card>
  )
}

/** A rate paid as typed: a positive decimal with up to six places. */
const RATE = /^\d{1,9}(\.\d{1,6})?$/

function monthName(month: string): string {
  return new Date(`${month}-01T00:00:00Z`).toLocaleDateString('en-GB', { month: 'long', year: 'numeric', timeZone: 'UTC' })
}

/**
 * The rate the workspace paid each month (PRD v2 FXT AC2): what the bank or card charged per
 * USD, from the statement. Admins enter or remove it; everyone sees who entered each and when.
 * A month without one is read at the market rate, marked estimated (AC7).
 */
function RatePaidCard({ tenantId }: { tenantId: string }) {
  const api = useApi()
  const qc = useQueryClient()
  const paid = useQuery({ queryKey: ['rates-paid', tenantId], queryFn: () => api.ratesPaid(tenantId) })
  // This month, fixed when the card opens.
  const [thisMonth] = useState(() => new Date().toISOString().slice(0, 7))
  const [month, setMonth] = useState(thisMonth)
  const [rate, setRate] = useState('')
  const [saved, setSaved] = useState('')
  const refresh = () => {
    // Every amount in the paid-in currency now reads at the rate paid, converted by the API.
    forgetShown(api)
    void qc.invalidateQueries()
  }
  const monthOk = /^\d{4}-\d{2}$/.test(month) && month <= thisMonth
  // The month's official average next to the rate typed (review r2 item 6).
  const official = useQuery({
    queryKey: ['official-rate', tenantId, month],
    queryFn: () => api.officialRate(tenantId, month),
    enabled: monthOk && paid.data?.canEdit === true,
  })
  const save = useMutation({
    // confirm: the admin has checked a rate the API found far from the official average.
    mutationFn: (confirm: boolean) => api.setRatePaid(tenantId, month, rate.trim(), confirm),
    onSuccess: () => {
      setSaved(`Saved the rate for ${monthName(month)}.`)
      setRate('')
      refresh()
    },
  })
  const remove = useMutation({
    mutationFn: (m: string) => api.deleteRatePaid(tenantId, m),
    onSuccess: (_, m) => {
      setSaved(`Removed the rate for ${monthName(m)}.`)
      refresh()
    },
  })
  const data = paid.data
  if (!data || data.currency === 'USD') return null
  // Up to six places, as the API keeps a rate, above zero; sent as the decimal string typed (review B1).
  const valid = RATE.test(rate.trim()) && /[1-9]/.test(rate) && monthOk
  const far = save.error instanceof ApiError && save.error.code === RATE_FAR
  const average = official.data?.rate
  return (
    <Card className="flex flex-col gap-4">
      <section aria-labelledby="rate-paid-title" className="flex flex-col gap-4">
        <div>
          <h2 id="rate-paid-title" className="text-base font-semibold">
            Rate you paid
          </h2>
          <p className="mt-1 text-sm text-secondary">
            What your bank or card charged for 1 USD each month, from the statement. Amounts in {data.currency} use it,
            and we show the gap against the official rate. A month without one uses the market rate, marked estimated.
          </p>
        </div>
        {data.canEdit && (
          <form
            className="flex flex-col gap-3"
            onSubmit={(e) => {
              e.preventDefault()
              setSaved('')
              save.mutate(false)
            }}
          >
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              {/* type=month falls back to a text box in some browsers (MDN): the pattern and hint keep YYYY-MM there, and the API checks it. */}
              <Field
                label="Month"
                type="month"
                max={thisMonth}
                pattern="[0-9]{4}-[0-9]{2}"
                hint="Year and month, as YYYY-MM"
                value={month}
                onChange={(e) => setMonth(e.target.value)}
              />
              <Field
                label={`${data.currency} per 1 USD`}
                type="number"
                inputMode="decimal"
                min="0"
                step="any"
                hint={
                  average
                    ? `Official average for ${monthName(month)}: ${data.currency} ${formatRate(average)}`
                    : official.data && 'No official rate for that month'
                }
                value={rate}
                onChange={(e) => setRate(e.target.value)}
              />
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button type="submit" disabled={!valid || save.isPending}>
                Save rate
              </Button>
              <span aria-live="polite" className="text-xs text-good-ink">
                {saved}
              </span>
            </div>
            {save.error && (
              <Alert tone={far ? 'warning' : 'error'}>
                {save.error instanceof ApiError ? save.error.message : 'Could not save. Try again.'}
                {/* A rate far from the official average: the admin checks the statement, then confirms. */}
                {far && (
                  <Button type="button" variant="secondary" className="ml-2" disabled={save.isPending} onClick={() => save.mutate(true)}>
                    Save anyway
                  </Button>
                )}
              </Alert>
            )}
          </form>
        )}
        {data.months.length === 0 ? (
          <p className="text-sm text-secondary">No rate entered yet.</p>
        ) : (
          <ul className="flex flex-col divide-y divide-border text-sm" aria-label="Rates you paid">
            {data.months.map((r) => (
              <li key={r.month} className="flex flex-wrap items-center justify-between gap-2 py-2">
                <span>
                  <span className="font-medium">{monthName(r.month)}</span>: 1 USD = {r.currency} {formatRate(r.rate)}
                  <span className="block text-xs text-muted">
                    Entered by {r.enteredBy ?? 'a former member'} on{' '}
                    {new Date(r.enteredAt).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })}
                  </span>
                </span>
                {data.canEdit && (
                  <Button variant="secondary" disabled={remove.isPending} onClick={() => remove.mutate(r.month)}>
                    Remove<span className="sr-only"> the rate for {monthName(r.month)}</span>
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
        {remove.error && <Alert tone="error">Could not remove it. Try again.</Alert>}
      </section>
    </Card>
  )
}

/** The workspace's name (in the header, emails and reports). Admins only. */
function WorkspaceIdentity({ tenant }: { tenant: Tenant }) {
  const api = useApi()
  const qc = useQueryClient()
  const [name, setName] = useState(tenant.name)
  const save = useMutation({
    mutationFn: () => api.updateTenant(tenant.id, { name: name.trim() }),
    onSuccess: (updated) => {
      qc.setQueryData(['tenant', tenant.id], updated)
      void qc.invalidateQueries({ queryKey: ['me'] })
      void qc.invalidateQueries({ queryKey: ['audit-log', tenant.id] })
    },
  })
  const changed = name.trim() !== tenant.name && name.trim().length > 0
  return (
    <Card className="flex flex-col gap-4">
      <div>
        <h2 className="text-base font-semibold">Workspace name</h2>
        <p className="mt-1 text-sm text-secondary">
          Shown in the header and in every email and monthly report. Choose who gets the monthly report on the{' '}
          <Link to="/reports" className="text-link underline">
            Reports
          </Link>{' '}
          page.
        </p>
      </div>
      <form
        className="flex flex-wrap items-end gap-3"
        onSubmit={(e) => {
          e.preventDefault()
          if (changed) save.mutate()
        }}
      >
        <label className="flex min-w-60 flex-1 flex-col gap-1 text-sm">
          <span className="font-medium">Name</span>
          <input
            className="h-9 rounded-sm border border-border-strong bg-surface-1 px-3 text-sm"
            value={name}
            maxLength={120}
            onChange={(e) => setName(e.target.value)}
          />
        </label>
        <Button type="submit" disabled={!changed || save.isPending}>
          {save.isPending ? 'Saving…' : 'Save name'}
        </Button>
      </form>
      {save.error && <Alert tone="error">{errorText(save.error, 'Could not save. Try again.')}</Alert>}
      {save.isSuccess && !changed && <p className="text-xs text-good-ink">Saved.</p>}
    </Card>
  )
}

/** Another company gets its own workspace: members, cloud accounts and data stay apart. */
function NewWorkspaceCard() {
  return (
    <Card className="flex flex-col gap-3">
      <div>
        <h2 className="text-base font-semibold">Another company</h2>
        <p className="mt-1 text-sm text-secondary">
          Each company gets its own workspace, with its own members, cloud accounts and data. Switch between them in
          the header.
        </p>
      </div>
      <Link
        to="/onboarding"
        search={{ new: true }}
        className="inline-flex h-9 items-center self-start rounded-sm border border-border-strong px-4 text-sm font-medium text-primary hover:bg-surface-2"
      >
        Create another workspace
      </Link>
    </Card>
  )
}

/** Which rules run and how strict they are (PRD FR-REC-08). Saving re-runs them. */
function RuleSettingsCard({ tenantId, canEdit }: { tenantId: string; canEdit: boolean }) {
  const api = useApi()
  const view = useQuery({ queryKey: ['rule-settings', tenantId], queryFn: () => api.getRuleSettings(tenantId) })
  if (!view.data) return null
  // Keyed so the form starts again from what was saved.
  return (
    <RuleSettingsForm
      key={JSON.stringify(view.data.settings)}
      tenantId={tenantId}
      canEdit={canEdit}
      view={view.data}
    />
  )
}

function RuleSettingsForm({ tenantId, canEdit, view }: { tenantId: string; canEdit: boolean; view: RuleSettingsView }) {
  const api = useApi()
  const qc = useQueryClient()
  const [draft, setDraft] = useState<RuleSettings>(view.settings)
  const save = useMutation({
    mutationFn: (settings: RuleSettings) => api.saveRuleSettings(tenantId, settings),
    onSuccess: (updated) => {
      qc.setQueryData(['rule-settings', tenantId], updated)
      void qc.invalidateQueries({ queryKey: ['recommendations', tenantId] })
      void qc.invalidateQueries({ queryKey: ['recommendation-summary', tenantId] })
    },
  })
  const toggle = (rule: string, on: boolean) =>
    setDraft({
      ...draft,
      disabledRules: on ? draft.disabledRules.filter((r) => r !== rule) : [...draft.disabledRules, rule],
    })
  const changed = JSON.stringify(draft) !== JSON.stringify(view.settings)
  return (
    <Card className="flex flex-col gap-4">
      <div>
        <h2 className="text-base font-semibold">Recommendation rules</h2>
        <p className="mt-1 text-sm text-secondary">
          Choose what Cloudoptics looks for. Changes apply straight away to every cloud account in this workspace.
        </p>
      </div>
      <fieldset className="grid grid-cols-1 gap-2 sm:grid-cols-2" disabled={!canEdit}>
        <legend className="mb-1 text-sm font-medium">Look for</legend>
        {view.rules.map((rule) => (
          <label key={rule} className="flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              checked={!draft.disabledRules.includes(rule)}
              onChange={(e) => toggle(rule, e.target.checked)}
            />
            {RULES[rule] ?? rule}
          </label>
        ))}
      </fieldset>
      <fieldset className="grid grid-cols-1 gap-4 sm:grid-cols-3" disabled={!canEdit}>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Idle when CPU stays under</span>
          <select
            className={selectClass}
            value={draft.idleCpuPercent}
            onChange={(e) => setDraft({ ...draft, idleCpuPercent: Number(e.target.value) })}
          >
            {[1, 2, 3, 5, 10, 15, 20].map((n) => (
              <option key={n} value={n}>
                {n}%
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">For at least</span>
          <select
            className={selectClass}
            value={draft.idleDays}
            onChange={(e) => setDraft({ ...draft, idleDays: Number(e.target.value) })}
          >
            {[7, 14, 21, 30].map((n) => (
              <option key={n} value={n}>
                {n} days
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Skip resources tagged</span>
          <input
            className="h-9 rounded-sm border border-border-strong bg-surface-1 px-3 text-sm"
            value={draft.ignoreTag}
            maxLength={128}
            onChange={(e) => setDraft({ ...draft, ignoreTag: e.target.value })}
          />
        </label>
      </fieldset>
      <p className="text-xs text-muted">
        Add the tag above to any resource (with any value) and Cloudoptics will never suggest changing it.
      </p>
      <fieldset className="grid grid-cols-1 gap-4 sm:grid-cols-2" disabled={!canEdit}>
        <legend className="mb-1 text-sm font-medium">Non-production servers and databases (office-hours schedule)</legend>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Tag keys that say the environment</span>
          <input
            className="h-9 rounded-sm border border-border-strong bg-surface-1 px-3 text-sm"
            value={draft.nonprodTagKeys.join(',')}
            onChange={(e) => setDraft({ ...draft, nonprodTagKeys: e.target.value.split(',') })}
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Non-production when a tag value or name matches</span>
          <input
            className="h-9 rounded-sm border border-border-strong bg-surface-1 px-3 font-mono text-xs"
            value={draft.nonprodPattern}
            maxLength={200}
            spellCheck={false}
            onChange={(e) => setDraft({ ...draft, nonprodPattern: e.target.value })}
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Office hours start</span>
          <input
            type="time"
            className="h-9 rounded-sm border border-border-strong bg-surface-1 px-3 text-sm"
            value={draft.scheduleStart}
            onChange={(e) => setDraft({ ...draft, scheduleStart: e.target.value })}
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Office hours end</span>
          <input
            type="time"
            className="h-9 rounded-sm border border-border-strong bg-surface-1 px-3 text-sm"
            value={draft.scheduleEnd}
            onChange={(e) => setDraft({ ...draft, scheduleEnd: e.target.value })}
          />
        </label>
      </fieldset>
      <p className="text-xs text-muted">
        Servers and databases tagged or named as non-production that run day and night get a schedule for these hours,
        Monday to Friday, in this workspace's time zone. The pattern is a regular expression, matched ignoring case.
      </p>
      {save.error && (
        <Alert tone="error">{save.error instanceof ApiError ? save.error.message : 'Could not save. Try again.'}</Alert>
      )}
      {canEdit ? (
        <div className="flex items-center gap-3">
          <Button
            disabled={!changed || !draft.ignoreTag.trim() || !draft.nonprodPattern.trim() || save.isPending}
            onClick={() =>
              save.mutate({ ...draft, nonprodTagKeys: draft.nonprodTagKeys.map((k) => k.trim()).filter(Boolean) })
            }
          >
            {save.isPending ? 'Saving and re-checking…' : 'Save'}
          </Button>
          {changed && (
            <Button variant="ghost" onClick={() => setDraft(view.settings)}>
              Undo changes
            </Button>
          )}
        </div>
      ) : (
        <p className="text-xs text-muted">Only workspace admins can change these.</p>
      )}
    </Card>
  )
}

const ROLE_NAMES: Record<Role, string> = { admin: 'Admin', member: 'Member', viewer: 'Viewer' }

const ROLES: Record<Role, string> = {
  admin: 'Admin: everything, including connections and people',
  member: 'Member: works on recommendations',
  viewer: 'Viewer: reads everything, changes nothing',
}

function errorText(error: unknown, fallback: string): string {
  return error instanceof ApiError ? error.message : fallback
}

/** Who is in the workspace, and inviting people (PRD US-8.1). Everyone sees it; admins change it. */
function MembersCard({ tenantId, meId, isAdmin }: { tenantId: string; meId: string; isAdmin: boolean }) {
  const api = useApi()
  const qc = useQueryClient()
  const [email, setEmail] = useState('')
  const [role, setRole] = useState<Role>('viewer')
  const [notice, setNotice] = useState<string | null>(null)
  const members = useQuery({ queryKey: ['members', tenantId], queryFn: () => api.listMembers(tenantId) })
  const invites = useQuery({
    queryKey: ['invites', tenantId],
    queryFn: () => api.listInvites(tenantId),
    enabled: isAdmin,
  })
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ['members', tenantId] })
    void qc.invalidateQueries({ queryKey: ['invites', tenantId] })
    void qc.invalidateQueries({ queryKey: ['audit-log', tenantId] })
  }
  const invite = useMutation({
    mutationFn: () => api.inviteMember(tenantId, email, role),
    onSuccess: (made: Invite) => {
      setEmail('')
      setNotice(
        made.emailSent
          ? `Invited ${made.email}. They join when they sign in with that email.`
          : `Invited ${made.email}. The invite email could not be sent, so tell them to sign in with that email.`,
      )
      refresh()
    },
  })
  const revoke = useMutation({ mutationFn: (id: string) => api.revokeInvite(tenantId, id), onSuccess: refresh })
  // Removing or demoting the admin who connected Jira ends its access (ADR-033): the Jira card
  // reads its status again rather than showing the cached "connected".
  const memberChanged = () => {
    refresh()
    void qc.invalidateQueries({ queryKey: ['jira', tenantId] })
  }
  const change = useMutation({
    mutationFn: ({ userId, to }: { userId: string; to: Role }) => api.changeRole(tenantId, userId, to),
    onSuccess: memberChanged,
  })
  const remove = useMutation({ mutationFn: (userId: string) => api.removeMember(tenantId, userId), onSuccess: memberChanged })
  const failed = invite.error ?? revoke.error ?? change.error ?? remove.error
  const name = (m: Member) => (m.displayName ? `${m.displayName} (${m.email})` : m.email)
  return (
    <Card className="flex flex-col gap-4">
      <div>
        <h2 className="text-base font-semibold">Members</h2>
        <p className="mt-1 text-sm text-secondary">
          People who can open this workspace. Invited people join the first time they sign in with the invited email.
        </p>
      </div>
      <ul className="flex flex-col divide-y divide-border rounded-sm border border-border">
        {(members.data ?? []).map((m) => (
          <li key={m.userId} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-sm">
            <span className="min-w-0 break-words">
              {name(m)}
              {m.userId === meId && <span className="text-muted"> (you)</span>}
            </span>
            {isAdmin ? (
              <span className="flex items-center gap-2">
                <select
                  aria-label={`Role for ${m.email}`}
                  className={selectClass}
                  value={m.role}
                  disabled={change.isPending}
                  onChange={(e) => change.mutate({ userId: m.userId, to: e.target.value as Role })}
                >
                  {(Object.keys(ROLES) as Role[]).map((r) => (
                    <option key={r} value={r}>
                      {ROLE_NAMES[r]}
                    </option>
                  ))}
                </select>
                <Button
                  variant="ghost"
                  disabled={remove.isPending}
                  onClick={() => {
                    if (window.confirm(`Remove ${m.email} from this workspace?`)) remove.mutate(m.userId)
                  }}
                >
                  Remove
                </Button>
              </span>
            ) : (
              <span className="text-secondary">{ROLE_NAMES[m.role]}</span>
            )}
          </li>
        ))}
      </ul>
      {isAdmin && (
        <>
          <form
            className="grid grid-cols-1 gap-3 sm:grid-cols-[minmax(0,1fr)_minmax(0,14rem)_auto] sm:items-end"
            onSubmit={(e) => {
              e.preventDefault()
              setNotice(null)
              invite.mutate()
            }}
          >
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Invite by email</span>
              <input
                type="email"
                required
                className="h-9 rounded-sm border border-border-strong bg-surface-1 px-3 text-sm"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Role</span>
              <select className={selectClass} value={role} onChange={(e) => setRole(e.target.value as Role)}>
                {(Object.keys(ROLES) as Role[]).map((r) => (
                  <option key={r} value={r}>
                    {ROLES[r]}
                  </option>
                ))}
              </select>
            </label>
            <Button type="submit" disabled={!email.trim() || invite.isPending}>
              {invite.isPending ? 'Inviting…' : 'Invite'}
            </Button>
          </form>
          {notice && <Alert tone="info">{notice}</Alert>}
          {(invites.data ?? []).length > 0 && (
            <div className="flex flex-col gap-2">
              <h3 className="text-sm font-medium">Invited</h3>
              <ul className="flex flex-col divide-y divide-border rounded-sm border border-border">
                {(invites.data ?? []).map((i) => (
                  <li key={i.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-sm">
                    <span className="min-w-0 break-words">
                      {i.email} · {i.role}{' '}
                      <span className="text-muted">
                        {i.status === 'expired'
                          ? '(expired: invite again)'
                          : `(until ${new Date(i.expiresAt).toLocaleDateString()})`}
                      </span>
                    </span>
                    <Button variant="ghost" disabled={revoke.isPending} onClick={() => revoke.mutate(i.id)}>
                      Cancel invite
                    </Button>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}
      {failed && <Alert tone="error">{errorText(failed, 'Could not save. Try again.')}</Alert>}
    </Card>
  )
}

const ACTIONS: Record<string, string> = {
  'tenant.created': 'Created the workspace',
  'tenant.updated': 'Changed workspace settings',
  'fx.rate_paid.set': 'Entered the rate paid for a month',
  'fx.rate_paid.deleted': 'Removed the rate paid for a month',
  'connection.status_changed': 'Connection status changed',
  'connection.delete_ignored': 'Ignored a stack deletion report (the role still works)',
  'connection.stack_change_rejected': 'Kept the connection settings (the reported role did not work)',
  'connection.callback_refused': 'Refused a stack report for a disconnected account',
  'connection.intent_revoked': 'Withdrew a connection link',
  'recommendation.status_changed': 'Recommendation status changed',
  'recommendation.assigned': 'Recommendation assigned',
  'recommendation.savings_measured': 'Realised savings measured',
  'rule_settings.updated': 'Changed recommendation rules',
  'ingestion.reload_requested': 'Reloaded bills',
  'fx_rate.set': 'Exchange rate set',
  'invite.created': 'Invited someone',
  'invite.revoked': 'Cancelled an invite',
  'member.joined': 'Joined from an invite',
  'member.role_changed': 'Changed a member\'s role',
  'member.removed': 'Removed a member',
  'tenant.deletion_scheduled': 'Scheduled the workspace for deletion',
  'tenant.deletion_cancelled': 'Cancelled the workspace deletion',
  'tenant.data_deleted': 'Deleted the workspace’s data',
  'support_access.granted': 'Opened read-only support access to this workspace',
  'support_access.ended': 'Ended support access',
  'gcp.service_account_created': 'Made a Google Cloud account for a connection',
  'gcp.service_account_deleted': 'Deleted a connection’s Google Cloud account',
  'gcp.service_account_delete_failed': 'Could not delete a connection’s Google Cloud account yet (retried later)',
  'jira.connected': 'Connected Jira',
  'jira.reconnected': 'Connected Jira again',
  'jira.reconnect_needed': 'Jira needs connecting again',
  'jira.target_set': 'Chose where Jira issues go',
  'jira.disconnected': 'Disconnected Jira',
  'jira.issue_requested': 'Asked for a Jira issue',
  'jira.issue_created': 'Created a Jira issue',
  'jira.issue_failed': 'A Jira issue was not created',
}

/** Connection entries name the provider's account when the entry says which provider. */
const CONNECTION_ACTIONS: Record<string, (what: string) => string> = {
  'connection.created': (what) => `Connected ${what}`,
  'connection.disconnected': (what) => `Disconnected ${what}`,
  'connection.reconnected': (what) => `Reconnected ${what}`,
  'connection.data_deletion_requested': (what) => `Asked to delete ${what}’s data`,
  'connection.data_deleted': (what) => `Deleted ${what}’s data`,
}

function actionLabel(entry: AuditEntry): string {
  const connection = CONNECTION_ACTIONS[entry.action]
  if (!connection) return ACTIONS[entry.action] ?? entry.action
  const after = entry.after ?? {}
  // AWS entries carry awsAccountId and, before ADR-018, no provider.
  const provider = asProvider(after.provider) ?? (typeof after.awsAccountId === 'string' ? 'aws' : undefined)
  const what =
    provider === 'aws'
      ? 'an AWS account'
      : provider === 'gcp'
        ? 'a Google Cloud billing account'
        : provider === 'azure'
          ? after.scopeType === 'billing_account'
            ? 'an Azure billing account'
            : 'an Azure subscription'
          : provider === 'digitalocean'
            ? `a ${PROVIDER_LABEL.digitalocean} team`
            : 'a cloud account'
  return connection(what)
}

function who(entry: AuditEntry): string {
  if (entry.actor.type === 'system') return 'Cloudoptics (automatic)'
  if (entry.actor.type === 'staff') {
    const name = entry.actor.name ?? entry.actor.email
    return name ? `Cloudoptics support (${name})` : 'Cloudoptics support'
  }
  return entry.actor.name ?? entry.actor.email ?? 'A former member'
}

function change(entry: AuditEntry): string {
  const after = entry.after ?? {}
  const before = entry.before ?? {}
  if (entry.action === 'support_access.granted' && typeof after.justification === 'string') {
    const ticket = typeof after.ticketRef === 'string' ? ` (ticket ${after.ticketRef})` : ''
    const until =
      typeof after.expiresAt === 'string'
        ? ` · ${String(after.durationMinutes)} minutes, until ${new Date(after.expiresAt).toLocaleString('en-GB')}`
        : ''
    return `Reason: ${after.justification}${ticket}${until}`
  }
  if (entry.action === 'support_access.ended' && typeof after.requests === 'number') {
    return `${after.requests.toLocaleString('en')} read-only requests made`
  }
  if (typeof after.rowsDeleted === 'number') {
    const accounts =
      Array.isArray(after.accounts) && after.accounts.length
        ? `${accountLabel(asProvider(after.provider), after.accounts.join(', '))}: `
        : ''
    return `${accounts}${after.rowsDeleted.toLocaleString('en')} records deleted, each table checked to be empty`
  }
  if (typeof after.scheduledFor === 'string') {
    return `deleted on ${new Date(after.scheduledFor).toLocaleDateString('en-GB', { dateStyle: 'long' })} unless cancelled`
  }
  if (typeof after.status === 'string') {
    const from = typeof before.status === 'string' ? `${before.status} → ` : ''
    const reason = typeof after.reason === 'string' && after.reason ? ` (${after.reason})` : ''
    return `${from}${after.status}${reason}`
  }
  if (typeof after.awsAccountId === 'string') return accountLabel(asProvider(after.provider), after.awsAccountId)
  const keys = Object.keys(after)
  return keys.length ? keys.map((k) => `${k}: ${String(after[k])}`).join(', ') : ''
}

/** The workspace audit trail (PRD FR-SEC-05): who did what, and when. Admins only. */
function AuditLog({ tenantId }: { tenantId: string }) {
  const api = useApi()
  const log = useInfiniteQuery({
    queryKey: ['audit-log', tenantId],
    queryFn: ({ pageParam }) => api.auditLog(tenantId, pageParam),
    initialPageParam: undefined as number | undefined,
    getNextPageParam: (last) => last.nextBefore ?? undefined,
  })
  const entries = log.data?.pages.flatMap((p) => p.entries) ?? []
  const verified = log.data?.pages[0]?.verified
  return (
    <Card className="p-0">
      <div className="border-b border-border px-5 py-4">
        <h2 className="text-base font-semibold">Audit log</h2>
        <p className="text-sm text-secondary">
          Every change to this workspace, newest first. Entries cannot be edited or removed.
        </p>
      </div>
      {verified === false && (
        <div className="px-5 pt-4">
          <Alert tone="error">The audit log failed its integrity check. Contact Cloudoptics support.</Alert>
        </div>
      )}
      {log.isLoading && <p className="px-5 py-4 text-sm text-secondary">Loading…</p>}
      {log.error && <p className="px-5 py-4 text-sm text-secondary">Only workspace admins can see the audit log.</p>}
      <ul className="divide-y divide-border">
        {entries.map((e) => (
          <li key={e.id} className="flex flex-wrap items-baseline justify-between gap-2 px-5 py-3">
            <div className="min-w-0">
              <p className="text-sm">
                <span className="font-medium">{who(e)}</span> · {actionLabel(e)}
              </p>
              <p className="truncate text-xs text-muted">{change(e)}</p>
            </div>
            <time className="shrink-0 text-xs text-muted tabular-nums" dateTime={e.occurredAt}>
              {new Date(e.occurredAt).toLocaleString('en-GB')}
            </time>
          </li>
        ))}
      </ul>
      {log.hasNextPage && (
        <div className="border-t border-border px-5 py-3">
          <Button variant="secondary" disabled={log.isFetchingNextPage} onClick={() => void log.fetchNextPage()}>
            Load older entries
          </Button>
        </div>
      )}
    </Card>
  )
}

function SectionHeading({ id, children }: { id: SettingsSection; children: string }) {
  return (
    <h2 id={`settings-${id}`} className="scroll-mt-4 text-sm font-semibold uppercase tracking-wide text-muted">
      {children}
    </h2>
  )
}

const LABEL = Object.fromEntries(SECTIONS.map((s) => [s.id, s.label])) as Record<SettingsSection, string>

export function Settings({ section }: { section?: SettingsSection } = {}) {
  const { me, tenantId, tenant } = useWorkspace()
  const role = me?.memberships.find((m) => m.tenantId === tenantId)?.role
  const isAdmin = role === 'admin'
  // A section link scrolls to its part of the page (jsdom has no scrollIntoView).
  useEffect(() => {
    if (section) document.getElementById(`settings-${section}`)?.scrollIntoView?.({ behavior: 'smooth' })
  }, [section, role])
  return (
    <div className="flex flex-col gap-6">
      <div>
        <h1 className="text-2xl font-semibold">Settings</h1>
        <p className="text-sm text-secondary">Your workspace, what Cloudoptics looks for, and who changed what.</p>
      </div>
      <SettingsLayout current={section ?? null} role={role} billing={tenant.data?.billing === true}>
        {tenantId !== null && me && role !== undefined && (
          <>
            <SectionHeading id="users">{LABEL.users}</SectionHeading>
            <MembersCard tenantId={tenantId} meId={me.id} isAdmin={isAdmin} />
            <SectionHeading id="notifications">{LABEL.notifications}</SectionHeading>
            <NotificationsCard tenantId={tenantId} role={role} />
            <SectionHeading id="preferences">{LABEL.preferences}</SectionHeading>
            {isAdmin && tenant.data && <WorkspaceSettings tenant={tenant.data} />}
            <RatePaidCard tenantId={tenantId} />
            {tenant.data?.deployAdvice === true && tenant.data.engineerDayCost !== undefined && <DayRateCard tenant={tenant.data} isAdmin={isAdmin} />}
            {tenant.data?.deployAdvice === true && tenant.data.narrativeEnabled !== undefined && <WordingCard tenant={tenant.data} isAdmin={isAdmin} />}
            <RuleSettingsCard tenantId={tenantId} canEdit={isAdmin} />
          </>
        )}
        {tenantId !== null && isAdmin && (
          <>
            <SectionHeading id="security">{LABEL.security}</SectionHeading>
            <AuditLog tenantId={tenantId} />
          </>
        )}
        {tenantId !== null && isAdmin && tenant.data && (
          <>
            <SectionHeading id="workspace">{LABEL.workspace}</SectionHeading>
            <WorkspaceIdentity tenant={tenant.data} />
            {tenant.data.jiraIssues === true && (
              <Suspense fallback={null}>
                <JiraCard tenantId={tenantId} />
              </Suspense>
            )}
            <NewWorkspaceCard />
            <DeletionHistory tenantId={tenantId} />
            <DangerZone tenant={tenant.data} />
          </>
        )}
      </SettingsLayout>
    </div>
  )
}

const NOTIFICATION_KINDS: { key: keyof NotificationChoices; label: string; detail: string; roles: Role[] }[] = [
  {
    key: 'weeklyDigest',
    label: 'Weekly digest',
    detail: 'Monday from 07:00 workspace time: last week’s spend, top recommendations, budgets and anomalies.',
    roles: ['admin', 'member', 'viewer'],
  },
  {
    key: 'anomalyAlert',
    label: 'Anomaly alerts',
    detail: 'When a day’s spend on a service is well above normal.',
    roles: ['admin', 'member'],
  },
  {
    key: 'monthlyReport',
    label: 'Monthly report',
    detail: 'On the 3rd working day of each month: the month before, in the currency you read amounts in.',
    roles: ['admin', 'member', 'viewer'],
  },
  {
    key: 'commitmentExpiry',
    label: 'Commitment expiry',
    detail: 'When a Savings Plan or Reserved Instance ends in 60, 30 and 15 days.',
    roles: ['admin', 'member'],
  },
  {
    key: 'creditsAlert',
    label: 'Credits countdown',
    detail: 'When your AWS credits are 90, 30 and 7 days from running out, with what to cut first.',
    roles: ['admin'],
  },
]

function NotificationsCard({ tenantId, role }: { tenantId: string; role: Role }) {
  const api = useApi()
  const qc = useQueryClient()
  const prefs = useQuery({
    queryKey: ['notification-preferences', tenantId],
    queryFn: () => api.getNotificationPreferences(tenantId),
  })
  const onSaved = (updated: Awaited<ReturnType<typeof api.getNotificationPreferences>>) =>
    qc.setQueryData(['notification-preferences', tenantId], updated)
  const mine = useMutation({
    mutationFn: (change: Partial<NotificationChoices>) => api.saveMyNotifications(tenantId, change),
    onSuccess: onSaved,
  })
  const defaults = useMutation({
    mutationFn: (change: Partial<NotificationChoices>) => api.saveNotificationDefaults(tenantId, change),
    onSuccess: onSaved,
  })
  const [showPreview, setShowPreview] = useState(false)
  const preview = useQuery({
    queryKey: ['digest-preview', tenantId],
    queryFn: () => api.digestPreview(tenantId),
    enabled: showPreview,
    retry: false,
  })
  const kinds = NOTIFICATION_KINDS.filter((k) => k.roles.includes(role))
  const error = mine.error ?? defaults.error
  return (
    <Card className="flex flex-col gap-4">
      <div>
        <h2 className="text-base font-semibold">Email notifications</h2>
        <p className="mt-1 text-sm text-secondary">
          Choose the optional emails you get from this workspace.
          {role === 'admin' && ' Admins always get an email when a cloud connection stops working.'} Budget
          alerts go to the people each budget names.
        </p>
      </div>
      {prefs.data && (
        <fieldset className="flex flex-col gap-3">
          <legend className="mb-1 text-sm font-medium">Send me</legend>
          {kinds.map((k) => (
            <label key={k.key} className="flex items-start gap-2 text-sm">
              <input
                type="checkbox"
                className="mt-1"
                checked={prefs.data.mine[k.key]}
                disabled={mine.isPending}
                onChange={(e) => mine.mutate({ [k.key]: e.target.checked })}
              />
              <span>
                <span className="font-medium">{k.label}</span>
                <span className="block text-xs text-muted">{k.detail}</span>
              </span>
            </label>
          ))}
        </fieldset>
      )}
      {prefs.data && role === 'admin' && (
        <fieldset className="flex flex-col gap-2">
          <legend className="mb-1 text-sm font-medium">Workspace default (for members who have not chosen)</legend>
          {NOTIFICATION_KINDS.map((k) => (
            <label key={k.key} className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                aria-label={`${k.label} by default`}
                checked={prefs.data.defaults[k.key]}
                disabled={defaults.isPending}
                onChange={(e) => defaults.mutate({ [k.key]: e.target.checked })}
              />
              {k.label} on by default
            </label>
          ))}
        </fieldset>
      )}
      {error && <Alert tone="error">{error instanceof ApiError ? error.message : 'Could not save. Try again.'}</Alert>}
      <div className="flex flex-col gap-3">
        <div>
          <Button variant="secondary" onClick={() => setShowPreview(!showPreview)}>
            {showPreview ? 'Hide the digest' : 'Preview last week’s digest'}
          </Button>
        </div>
        {showPreview && preview.isLoading && <p className="text-sm text-secondary">Loading…</p>}
        {showPreview && preview.error && (
          <Alert tone="info">
            {preview.error instanceof ApiError && preview.error.status === 404
              ? 'No bills for last week yet, so there is no digest to show.'
              : preview.error.message}
          </Alert>
        )}
        {showPreview && preview.data && (
          <div className="flex flex-col gap-2 rounded-sm border border-border p-3">
            <p className="text-sm">
              <span className="text-muted">Subject: </span>
              <span className="font-medium">{preview.data.subject}</span>
            </p>
            <iframe
              title="Weekly digest preview"
              sandbox=""
              srcDoc={`<!doctype html><meta charset="utf-8"><body style="font:14px system-ui,sans-serif;background:#fff;color:#0b0b0b;margin:8px">${preview.data.html}</body>`}
              className="h-96 w-full rounded-sm border border-border bg-white"
            />
          </div>
        )}
      </div>
    </Card>
  )
}
