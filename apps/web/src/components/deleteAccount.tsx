import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from '@tanstack/react-router'
import { useRef, useState } from 'react'

import { ApiError } from '../api/types'
import { useApi } from '../app/context'
import { useEscapeToClose } from './overlay'
import { Alert, Button } from './ui'

// Deleting your own account (ADR-027; UK GDPR Art 17). The API checks the typed email and the
// last-admin rule; on success the session ends here too.

const inputClass = 'h-9 rounded-sm border border-border-strong bg-surface-1 px-3 text-sm'

/** True when the typed text is the email, ignoring case and spaces around it (as the API). */
export function emailMatches(typed: string, email: string): boolean {
  return typed.trim().toLowerCase() === email.trim().toLowerCase()
}

export function DeleteAccount({ email }: { email: string }) {
  const api = useApi()
  const qc = useQueryClient()
  const navigate = useNavigate()
  const [open, setOpen] = useState(false)
  const [typed, setTyped] = useState('')
  const trigger = useRef<HTMLButtonElement>(null)
  const panel = useRef<HTMLFormElement>(null)
  useEscapeToClose(open, () => setOpen(false), trigger, panel)
  const remove = useMutation({
    mutationFn: () => api.deleteMe(typed.trim()),
    onSuccess: () => {
      api.signOut()
      qc.clear()
      void navigate({ to: '/sign-in' })
    },
  })
  return (
    <div className="flex flex-col gap-3 text-sm">
      <p className="text-secondary">
        Deleting your account removes your name, email and sign-in from Cloudoptics, takes you out of every workspace
        and deletes the exports you made and the invitations sent to you. Workspace audit logs keep their entries, shown
        as made by a deleted user, with the IP address and browser recorded at the time. Audit entries written by
        earlier versions of Cloudoptics, and our record of emails sent, may keep your email address until their
        retention period ends. Your workspaces and their data stay with their other members. This cannot be undone.
      </p>
      <p className="text-secondary">
        If you are a workspace’s only admin, first make another member an admin, or delete the workspace.
      </p>
      {open ? (
        <form
          ref={panel}
          className="flex flex-col gap-2 rounded-sm border border-critical-ink/40 bg-critical-soft/40 p-3"
          onSubmit={(e) => {
            e.preventDefault()
            remove.mutate()
          }}
        >
          <label className="flex flex-col gap-1">
            <span className="font-medium">
              Type your email address <span className="break-all">{email}</span> to confirm
            </span>
            <input
              className={inputClass}
              type="email"
              value={typed}
              autoComplete="off"
              onChange={(e) => setTyped(e.target.value)}
            />
          </label>
          {remove.error && (
            <Alert tone="error">
              {remove.error instanceof ApiError ? remove.error.message : 'Something went wrong. Try again.'}
            </Alert>
          )}
          <div className="flex flex-wrap gap-2">
            <Button type="submit" disabled={!emailMatches(typed, email) || remove.isPending}>
              {remove.isPending ? 'Deleting…' : 'Delete my account'}
            </Button>
            <Button variant="ghost" onClick={() => setOpen(false)}>
              Keep my account
            </Button>
          </div>
        </form>
      ) : (
        <div>
          <Button ref={trigger} variant="secondary" onClick={() => setOpen(true)}>
            Delete my account…
          </Button>
        </div>
      )}
    </div>
  )
}
