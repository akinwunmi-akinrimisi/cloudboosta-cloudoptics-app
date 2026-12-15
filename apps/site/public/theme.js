// Theme: light (Clear Ledger) or dark (Night Ops). Loaded synchronously in <head> so data-theme is
// set before first paint (no flash of the wrong theme). The CSP allows scripts from this origin
// only, so this is a file, not an inline script. A saved choice (localStorage) wins; otherwise the
// OS setting decides, and follows it if it changes. The header button (data-theme-toggle) flips it.
;(function (d, w) {
  var KEY = 'cloudoptics-theme'
  var root = d.documentElement
  var mq = w.matchMedia('(prefers-color-scheme: dark)')
  var saved = null
  try {
    saved = w.localStorage.getItem(KEY)
  } catch (e) {}
  if (saved !== 'light' && saved !== 'dark') saved = null
  function apply(theme) {
    root.setAttribute('data-theme', theme)
    var b = d.querySelector('[data-theme-toggle]')
    if (b) b.setAttribute('aria-pressed', theme === 'dark' ? 'true' : 'false')
  }
  apply(saved || (mq.matches ? 'dark' : 'light'))
  var onChange = function () {
    if (!saved) apply(mq.matches ? 'dark' : 'light')
  }
  if (mq.addEventListener) mq.addEventListener('change', onChange)
  d.addEventListener('DOMContentLoaded', function () {
    var b = d.querySelector('[data-theme-toggle]')
    if (!b) return
    b.hidden = false
    apply(root.getAttribute('data-theme'))
    b.addEventListener('click', function () {
      saved = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark'
      try {
        w.localStorage.setItem(KEY, saved)
      } catch (e) {}
      apply(saved)
    })
  })
})(document, window)
