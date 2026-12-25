// Times as the staff screens show them (the support page and the build requests, 3d-10d).

/**
 * The API's time cut to milliseconds. Pydantic sends microseconds ("…33.481207Z"), but ECMA-262
 * defines Date parsing only for its own format, with 3 fraction digits (more are
 * implementation-defined), and HTML's `datetime` allows 1 to 3 (WHATWG §2.3.5.4).
 */
export const toMilliseconds = (iso: string): string => iso.replace(/(\.\d{3})\d+/, '$1')

/** The API's time as a Date. */
export const instant = (iso: string): Date => new Date(toMilliseconds(iso))

/**
 * A moment as the reader's clock shows it, with the zone named so a summer-time hour is never
 * ambiguous: "16 Dec 2026, 10:00 GMT+1", "5 Jul 2026, 13:00 BST". English month names and a
 * 24-hour clock (en-GB, as every date in the app), in the viewer's own time zone (no `timeZone`
 * option, so the browser's). Component options, since `timeZoneName` can't be combined with
 * `dateStyle` or `timeStyle` (ECMA-402 throws a TypeError).
 */
export function dayAndTime(iso: string): string {
  return instant(iso).toLocaleString('en-GB', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    timeZoneName: 'short',
  })
}
