// The app's host serves its files without response headers of our choosing, and a <meta>
// Content-Security-Policy cannot carry frame-ancestors (CSP Level 3, §3.3 "The <meta> element":
// "Neither are the report-uri, frame-ancestors, and sandbox directives", read 26 Dec 2026).
// Until the front end is served with a frame-ancestors header (ADR-034), the entry module
// checks for a frame itself: inside a frame the app does not start and shows this notice.

export const FRAMED_NOTICE = 'Cloudoptics opens only in its own window.'

/** Whether this page is shown inside a frame of another page (or of itself). */
export function isFramed(win: Window): boolean {
  try {
    return win.top !== win.self
  } catch {
    return true // a top window that cannot be compared is another page's
  }
}

/** Replaces the page with the notice and a link that opens the app in its own window. */
export function showFramedNotice(root: HTMLElement, href: string): void {
  const notice = document.createElement('p')
  notice.textContent = FRAMED_NOTICE
  const open = document.createElement('a')
  open.href = href
  open.target = '_blank'
  open.rel = 'noopener noreferrer'
  open.textContent = 'Open Cloudoptics'
  root.replaceChildren(notice, open)
}
