/**
 * A change in percent with its sign, worded as the API words it (trends/changes.percent_change):
 * a change that is not zero never reads as zero ("under 1%"), and no change reads "0%".
 */
export function percentChange(percent: number, changed: boolean): string {
  if (Math.abs(percent) < 1) return changed ? 'under 1%' : '0%'
  return `${percent > 0 ? '+' : ''}${percent.toFixed(0)}%`
}
