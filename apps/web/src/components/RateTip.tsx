import { useEffect, useId, useState, type ReactNode } from 'react'

/**
 * A value whose explanation opens on hover, on keyboard focus and on tap (WCAG 2.2 1.4.13:
 * dismissible with Escape without moving the pointer, hoverable, and it stays until the pointer
 * or focus leaves). The trigger is a real button, so it has a name and a role (4.1.2) and the
 * tip is its description. Not for use inside another link or button.
 */
export function RateTip({ children, tip }: { children: ReactNode; tip: string }) {
  const id = useId()
  const [hover, setHover] = useState(false)
  const [focus, setFocus] = useState(false)
  const [dismissed, setDismissed] = useState(false)
  const open = (hover || focus) && !dismissed
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setDismissed(true)
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [open])
  return (
    <span
      className="relative inline-block"
      onMouseEnter={() => {
        setHover(true)
        setDismissed(false)
      }}
      onMouseLeave={() => setHover(false)}
    >
      <button
        type="button"
        aria-describedby={`${id}-tip`}
        onFocus={() => {
          setFocus(true)
          setDismissed(false)
        }}
        onBlur={() => setFocus(false)}
        onClick={() => setDismissed((d) => !d && !focus)}
        className="cursor-help text-inherit underline decoration-dotted decoration-1 underline-offset-4"
      >
        {children}
      </button>
      {/* The gap under the trigger is padding inside the tip, not a margin outside it: the
          pointer crosses the tip's own box on its way down, so the tip stays open (1.4.13
          hoverable; review S6). */}
      <span id={`${id}-tip`} role="tooltip" hidden={!open} className="absolute top-full left-0 z-20 w-64 max-w-[80vw] pt-1">
        <span className="block rounded-sm border border-border-strong bg-surface-1 p-2 text-left text-xs font-normal text-primary shadow-card">
          {tip}
        </span>
      </span>
    </span>
  )
}
