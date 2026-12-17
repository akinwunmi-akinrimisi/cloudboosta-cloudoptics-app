import type { CurrencyMode, FxRate } from '../lib/currency'
import { ruleText } from '../pages/applications/words'
import { nodeBadge, type DiagramAmounts } from './amounts'
import { endName, kindLabel, linkText, nodeNotes, placeTotals, provenanceText, tableLinks, tableOrder, whereText } from './model'
import type { Diagram } from './types'

// The diagram as tables (WCAG 1.1.1 long description; ADR-023 §9 "an accessible table of
// nodes, edges and costs"): everything the drawing shows, in words. The page offers it at every
// width, and falls back to it when the drawing is too big or the layout fails.

const th = 'py-2 pr-3 font-medium'

export function DiagramTable({
  diagram: d,
  amounts,
  fx,
  view,
}: {
  diagram: Diagram
  amounts: DiagramAmounts | null
  fx: FxRate | null
  view: CurrencyMode
}) {
  const nodes = tableOrder(d)
  const links = tableLinks(d)
  const days = d.period?.days ?? null
  const places = amounts ? placeTotals(d, amounts.box) : []
  return (
    <div className="flex flex-col gap-6">
      <div className="overflow-x-auto" role="region" aria-label={`Resources in ${d.name}`} tabIndex={0}>
        <table className="w-full text-left text-sm">
          <caption className="sr-only">Resources in {d.name}</caption>
          <thead className="text-secondary">
            <tr>
              <th scope="col" className={th}>Resource</th>
              <th scope="col" className={th}>Type</th>
              <th scope="col" className={th}>Where</th>
              <th scope="col" className={th}>Cost for this application</th>
              <th scope="col" className={th}>How it&apos;s counted</th>
              <th scope="col" className={th}>Notes</th>
            </tr>
          </thead>
          <tbody>
            {nodes.map((n) => (
              <tr key={n.nodeId} className="border-t border-border align-top">
                <th scope="row" className="py-2 pr-3 font-medium break-words">
                  {n.label}
                </th>
                <td className="py-2 pr-3">{kindLabel(n.kind)}</td>
                <td className="py-2 pr-3">{whereText(d, n)}</td>
                <td className="py-2 pr-3 tabular-nums">
                  {nodeBadge(n, amounts, fx, view) ?? (amounts === null && d.costState === 'pending' ? 'Updating costs…' : '')}
                </td>
                <td className="py-2 pr-3">{n.possible ? ruleText('excluded_low_confidence', null) : n.rule ? ruleText(n.rule, n.note) : ''}</td>
                <td className="py-2 pr-3">{nodeNotes(n).join(' ')}</td>
              </tr>
            ))}
          </tbody>
          {amounts && (
            <tfoot>
              {amounts.notDrawn !== null && (
                <tr className="border-t border-border">
                  <th scope="row" colSpan={3} className="py-2 pr-3 font-normal">
                    Other resources in this application (not drawn)
                  </th>
                  <td colSpan={3} className="py-2 pr-3 tabular-nums">{amounts.notDrawn}</td>
                </tr>
              )}
              {amounts.rounding !== null && (
                <tr className="border-t border-border">
                  <th scope="row" colSpan={3} className="py-2 pr-3 font-normal">
                    Rounding
                  </th>
                  <td colSpan={3} className="py-2 pr-3 tabular-nums">{amounts.rounding}</td>
                </tr>
              )}
              <tr className="border-t border-border-strong font-medium">
                <th scope="row" colSpan={3} className="py-2 pr-3">
                  {days === null ? 'Total' : `Total for the last ${days.toLocaleString()} complete ${days === 1 ? 'day' : 'days'}`}
                </th>
                <td colSpan={3} className="py-2 pr-3 tabular-nums">{amounts.total}</td>
              </tr>
            </tfoot>
          )}
        </table>
      </div>
      {places.length > 0 && (
        // The totals the drawing shows on each Region, VPC, Availability Zone and subnet box.
        <div className="overflow-x-auto" role="region" aria-label={`Totals by place in ${d.name}`} tabIndex={0}>
          <table className="w-full text-left text-sm">
            <caption className="sr-only">Totals by place in {d.name}</caption>
            <thead className="text-secondary">
              <tr>
                <th scope="col" className={th}>Place</th>
                <th scope="col" className={th}>Type</th>
                <th scope="col" className={th}>Cost for this application</th>
              </tr>
            </thead>
            <tbody>
              {places.map((p) => (
                <tr key={p.boxId} className="border-t border-border align-top">
                  <th scope="row" className="py-2 pr-3 font-medium break-words">
                    {p.place}
                  </th>
                  <td className="py-2 pr-3">{p.type}</td>
                  <td className="py-2 pr-3 tabular-nums">{p.total}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="overflow-x-auto" role="region" aria-label={`Links in ${d.name}`} tabIndex={0}>
        <table className="w-full text-left text-sm">
          <caption className="sr-only">Links in {d.name}</caption>
          <thead className="text-secondary">
            <tr>
              <th scope="col" className={th}>From</th>
              <th scope="col" className={th}>To</th>
              <th scope="col" className={th}>Link</th>
              <th scope="col" className={th}>How we know</th>
            </tr>
          </thead>
          <tbody>
            {links.length === 0 ? (
              <tr className="border-t border-border">
                <td colSpan={4} className="py-2 pr-3 text-secondary">No links between these resources.</td>
              </tr>
            ) : (
              links.map((e) => (
                <tr key={e.id} className="border-t border-border align-top">
                  <td className="py-2 pr-3 break-words">{endName(d, e.src)}</td>
                  <td className="py-2 pr-3 break-words">{endName(d, e.dst)}</td>
                  <td className="py-2 pr-3">{linkText(e)}</td>
                  <td className="py-2 pr-3">{provenanceText(e)}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  )
}
