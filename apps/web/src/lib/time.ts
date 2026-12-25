/**
 * A moment as the staff screens show one, e.g. "16 Dec 2026, 10:00": English month names and a
 * 24-hour clock (en-GB, as every date in the app), in the viewer's own time zone (no `timeZone`
 * option, so the browser's). The support page's `formatTime` (pages/Staff.tsx), moved here so the
 * build requests' times (3d-10d) read the same way.
 */
export function dayAndTime(iso: string): string {
  return new Date(iso).toLocaleString('en-GB', { dateStyle: 'medium', timeStyle: 'short' })
}
