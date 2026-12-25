import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from '@tanstack/react-router'
import type { ReactNode } from 'react'
import { useEffect, useState } from 'react'

import { ApiError, TERMS_REQUIRED_EVENT } from '../api/types'
import { Alert, Button, Card } from '../components/ui'
import { siteUrl } from '../lib/site'
import { useApi, useMe } from './context'

// Terms acceptance at sign-up (ADR-027): while the API asks for it (me.termsToAccept), a
// signed-in person sees this step instead of the app. The API refuses other requests with
// 403 terms_not_accepted; HttpApi then sends TERMS_REQUIRED_EVENT and this gate re-reads /v1/me
// (the terms may have changed while the app was open).
export function TermsGate({ children }: { children: ReactNode }) {
  const qc = useQueryClient()
  const me = useMe()
  useEffect(() => {
    const refresh = () => void qc.invalidateQueries({ queryKey: ['me'] })
    window.addEventListener(TERMS_REQUIRED_EVENT, refresh)
    return () => window.removeEventListener(TERMS_REQUIRED_EVENT, refresh)
  }, [qc])
  const version = me.data?.termsToAccept
  if (!version) return <>{children}</>
  return <TermsStep version={version} />
}

export function TermsStep({ version }: { version: string }) {
  const api = useApi()
  const qc = useQueryClient()
  const navigate = useNavigate()
  const [agreed, setAgreed] = useState(false)
  const accept = useMutation({
    mutationFn: () => api.acceptTerms(version),
    onSuccess: async (me) => {
      qc.setQueryData(['me'], me)
      // Requests refused before acceptance are asked again; invitations are accepted now too.
      await qc.invalidateQueries()
    },
    onError: (error) => {
      if (error instanceof ApiError && error.code === 'terms_version_changed') {
        void qc.invalidateQueries({ queryKey: ['me'] })
      }
    },
  })
  const link = 'text-link underline'
  return (
    <main className="flex min-h-screen items-center justify-center px-4 py-12">
      <Card className="flex w-full max-w-lg flex-col gap-4">
        <h1 className="text-xl font-semibold">Before you start</h1>
        <p className="text-sm text-secondary">
          To use Cloudoptics, please read and accept our{' '}
          <a className={link} href={siteUrl('/terms')} target="_blank" rel="noreferrer">
            Terms of Service
          </a>
          . Our{' '}
          <a className={link} href={siteUrl('/privacy')} target="_blank" rel="noreferrer">
            Privacy Notice
          </a>{' '}
          explains what we do with your information.
        </p>
        <form
          className="flex flex-col gap-4"
          onSubmit={(e) => {
            e.preventDefault()
            accept.mutate()
          }}
        >
          <label className="flex items-start gap-2 text-sm">
            <input
              type="checkbox"
              className="mt-0.5"
              checked={agreed}
              onChange={(e) => setAgreed(e.target.checked)}
            />
            <span>I have read and accept the Terms of Service (version {version}).</span>
          </label>
          {accept.error && (
            <Alert tone="error">
              {accept.error instanceof ApiError ? accept.error.message : 'Could not save. Try again.'}
            </Alert>
          )}
          <div className="flex flex-wrap gap-2">
            <Button type="submit" disabled={!agreed || accept.isPending}>
              {accept.isPending ? 'Saving…' : 'Accept and continue'}
            </Button>
            <Button
              variant="ghost"
              onClick={() => {
                api.signOut()
                qc.clear()
                void navigate({ to: '/sign-in' })
              }}
            >
              Sign out
            </Button>
          </div>
        </form>
      </Card>
    </main>
  )
}
