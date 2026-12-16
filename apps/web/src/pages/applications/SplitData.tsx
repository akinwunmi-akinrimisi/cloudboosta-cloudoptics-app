import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { ArrowLeft, Check, Copy, ExternalLink, FileText } from 'lucide-react'
import { useState } from 'react'

import { isAwsConsoleUrl, type SplitData as SplitStatus } from '../../api/costmap'
import { ApiError, type Connection } from '../../api/types'
import { useApi } from '../../app/context'
import { Alert, Button, Card } from '../../components/ui'
import { connectionLabel } from '../../lib/providers'
import { useWorkspace } from '../Workspace'
import { splitDataKey, useSplitData } from './CostSummary'

// The AWS split cost data opt-in (ADR-023 founder Q5, stage 3 Task 11). Everything here is done
// by the customer in AWS: Cloudoptics never changes the Cost Management preference, the export
// or a NAT gateway (AC8). We only read whether the export carries the data (GetExport, admins'
// "Check now") and whether split lines have arrived. Shown only while the API offers it.

export const CONSOLE_URL = 'https://console.aws.amazon.com/costmanagement/'

// The documented commands (Amazon VPC user guide, "Allocate NAT gateway costs", read 16 Dec
// 2026), with the network-interface granularity our split reads.
export const CREATE_POLICY = [
  'aws ec2 create-networking-flex-cost-allocation-policy \\',
  '    --network-resource-type natgw \\',
  `    --nat-fca-policy-document '{"ReportingGranularity":["eni"],"Dimensions":["data-transfer","data-processing"]}' \\`,
  '    --show-back-enabled \\',
  '    --description "Cloudoptics: split NAT gateway traffic by network interface" \\',
  '    --query FcaPolicyId --output text',
].join('\n')
export const ASSOCIATE_POLICY = [
  'aws ec2 associate-networking-flex-cost-allocation-policy \\',
  '    --fca-policy-id <the policy ID the first command printed> \\',
  '    --network-resource-ids <your NAT gateway ID, such as nat-0123456789abcdef0>',
].join('\n')

const day = (iso: string) =>
  new Date(`${iso}T00:00:00Z`).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })

function problem(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403) return 'Only a workspace admin can check the export.'
    if (error.status === 404) return 'Cloudoptics could not find this AWS account any more. Reload the page.'
    return error.message
  }
  return 'Something went wrong. Try again.'
}

export function SplitData() {
  const { me, tenantId, connections } = useWorkspace()
  const split = useSplitData(tenantId ?? '')
  if (tenantId === null) return null
  const role = me?.memberships.find((m) => m.tenantId === tenantId)?.role
  const byId = new Map((connections.data ?? []).map((c) => [c.id, c]))
  const offered = (split.data ?? []).filter((s) => s.offer)
  return (
    <div className="flex flex-col gap-6">
      <Link to="/applications" className="inline-flex items-center gap-1 text-sm text-link underline">
        <ArrowLeft size={16} aria-hidden="true" /> All applications
      </Link>
      <div className="flex flex-col gap-2">
        <h1 className="text-2xl font-semibold">Container and NAT gateway costs from AWS (optional)</h1>
        {split.isLoading && <p className="text-sm text-secondary">Loading…</p>}
        {split.error && <Alert tone="error">{problem(split.error)}</Alert>}
        {split.data && offered.length === 0 && <p className="text-sm text-secondary">Coming soon.</p>}
        {offered.length > 0 && (
          <div className="flex max-w-3xl flex-col gap-2 text-sm">
            <p>
              AWS can split the cost of shared servers between the containers that ran on them, and the traffic of a
              NAT gateway between the resources that sent it. Turning this on changes a setting in your AWS management
              account and adds lines to your bill export. Cloudoptics never changes it for you.
            </p>
            <p className="text-secondary">AWS starts from the current month; earlier days keep our estimate.</p>
          </div>
        )}
      </div>
      {offered.map((s) => (
        <Steps
          key={s.connectionId}
          tenantId={tenantId}
          status={s}
          connection={byId.get(s.connectionId)}
          admin={role === 'admin'}
          many={offered.length > 1}
        />
      ))}
    </div>
  )
}

function CommandBlock() {
  const [copied, setCopied] = useState(false)
  const text = `${CREATE_POLICY}\n\n${ASSOCIATE_POLICY}`
  return (
    <div className="flex flex-col gap-2">
      <div className="overflow-x-auto rounded-sm bg-surface-2" role="region" aria-label="Commands for NAT gateways" tabIndex={0}>
        <pre className="p-3 font-mono text-xs">
          <code>{text}</code>
        </pre>
        <div className="flex items-center gap-2 px-3 pb-3">
          <Button
            variant="secondary"
            className="h-8"
            aria-label="Copy the commands"
            onClick={() => void navigator.clipboard?.writeText(text).then(() => setCopied(true))}
          >
            {copied ? <Check size={16} aria-hidden="true" /> : <Copy size={16} aria-hidden="true" />} Copy
          </Button>
          <span aria-live="polite" className="text-secondary">
            {copied ? 'Copied.' : ''}
          </span>
        </div>
      </div>
      <p className="text-secondary">
        Run them in the account and Region that own the NAT gateway. Check the second command&apos;s output: a NAT
        gateway listed under FcaPolicyAssociationFailures was not added.
      </p>
    </div>
  )
}

function Status({ s }: { s: SplitStatus }) {
  switch (s.state) {
    case 'on': {
      const since = [
        s.containersSince ? `Containers split since ${day(s.containersSince)}` : null,
        s.networkingSince ? `NAT traffic since ${day(s.networkingSince)}` : null,
      ].filter(Boolean)
      return <p>{since.length ? `${since.join('; ')}.` : 'On.'}</p>
    }
    case 'waiting':
      return (
        <>
          <p>Your export includes split cost data. Waiting for the first lines; this can take 24 hours.</p>
          <p className="text-secondary">
            No split lines after 48 hours? Check step 1 is saved in the management account, and that you run ECS or EKS
            on EC2.
          </p>
        </>
      )
    case 'unknown':
      return <p>We couldn&apos;t check your export. Try again later.</p>
    default:
      return (
        <p>
          Off. Container costs per service show &quot;could not split&quot;, and NAT gateway costs use our estimate.
        </p>
      )
  }
}

function Steps({
  tenantId,
  status: s,
  connection,
  admin,
  many,
}: {
  tenantId: string
  status: SplitStatus
  connection: Connection | undefined
  admin: boolean
  many: boolean
}) {
  const api = useApi()
  const qc = useQueryClient()
  const [result, setResult] = useState<string | null>(null)
  const check = useMutation({
    mutationFn: () => api.checkSplitData(tenantId, s.connectionId),
    onMutate: () => setResult(null),
    onSuccess: (r) => {
      setResult(
        r.export === 'on'
          ? 'Your export includes split cost data.'
          : r.export === 'off'
            ? 'Not yet: your export does not include split cost data.'
            : "We couldn't check. Try again later.",
      )
      void qc.invalidateQueries({ queryKey: splitDataKey(tenantId) })
    },
    onError: (e) => setResult(problem(e)),
  })
  const ownExport = connection?.createCurExport === false
  const label = connection ? connectionLabel(connection) : 'AWS account'
  const stackLink = s.stackUpdateUrl && isAwsConsoleUrl(s.stackUpdateUrl) ? s.stackUpdateUrl : null
  // With several connections each has its own h2 (its name), so status and steps go one level down.
  const H = many ? 'h3' : 'h2'
  return (
    <Card>
      <div className="flex flex-col gap-6 text-sm">
        {many && <h2 className="text-lg font-semibold">{label}</h2>}
        <section aria-labelledby={`status-${s.connectionId}`} className="flex flex-col gap-1 rounded-sm bg-surface-2 p-3">
          <H id={`status-${s.connectionId}`} className="font-medium">
            Status{many ? ` for ${label}` : ''}
          </H>
          <Status s={s} />
          {s.state !== 'off' && (
            <p className="text-secondary">
              To turn it off, set the parameter back to false. We go back to our estimates on the next update.
            </p>
          )}
        </section>

        <section className="flex flex-col gap-2">
          <H className="font-medium">Step 1. In AWS, in your management account</H>
          <p>
            Open Billing and Cost Management &gt; Cost Management preferences. Under Split cost allocation data, tick
            Amazon ECS, Amazon EKS (choose Resource requests), and Networking flexible cost allocation. Save.
          </p>
          <p>
            <a
              href={CONSOLE_URL}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 text-link underline"
            >
              Open Cost Management preferences <ExternalLink size={14} aria-hidden="true" />
              <span className="sr-only"> (opens AWS in a new tab)</span>
            </a>
          </p>
          <p className="text-secondary">AWS gives us no way to read this setting, so we can&apos;t check it.</p>
          <p className="text-secondary">We&apos;ll know it worked when the lines appear (up to 24 hours).</p>
        </section>

        <section className="flex flex-col gap-2">
          <H className="font-medium">Step 2. Update the Cloudoptics stack</H>
          {ownExport ? (
            <p>Edit your CUR 2.0 export in Data Exports and select Split cost allocation data and Include resource IDs.</p>
          ) : !admin ? (
            <p>A workspace admin does this step.</p>
          ) : (
            <>
              {s.needsTemplate && <p className="font-medium">Update to version 2.2.0 first.</p>}
              <p>Set IncludeSplitCostAllocationData to true, tick the acknowledgement, and update.</p>
              {stackLink && (
                <div>
                  <a
                    href={stackLink}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex h-9 items-center justify-center gap-2 rounded-sm bg-btn px-4 text-sm font-medium text-on-btn hover:bg-btn-hover"
                  >
                    Open the stack update page <ExternalLink size={16} aria-hidden="true" />
                  </a>
                </div>
              )}
              <p className="text-secondary">AWS can&apos;t fill in the parameter for you on the update page.</p>
            </>
          )}
          {admin && (
            <div className="flex flex-wrap items-center gap-3">
              <Button variant="secondary" onClick={() => check.mutate()} disabled={check.isPending}>
                Check now
              </Button>
              <span aria-live="polite">{result}</span>
            </div>
          )}
        </section>

        <section id="nat-gateways" className="flex flex-col gap-2">
          <H className="font-medium">Step 3 (optional). NAT gateways</H>
          <p>
            For each NAT gateway, add a cost allocation policy (VPC console &gt; Networking flexible cost allocation
            policies &gt; Create policy: NAT gateways, Data transfer and Data processing, reporting by network
            interface).
          </p>
          <p>Or run these commands with the AWS CLI:</p>
          <CommandBlock />
          <p>
            Or use our small template for one NAT gateway. It adds the policy and nothing else, and gives Cloudoptics no
            access. Create a stack from it in CloudFormation and enter the NAT gateway ID.
          </p>
          <p>
            {/* The template is served from another origin, where browsers ignore `download`: the link
                opens it, and says so. */}
            <a href={s.natTemplateUrl} className="inline-flex items-center gap-1 text-link underline">
              <FileText size={14} aria-hidden="true" /> Open the NAT gateway template (YAML)
            </a>
          </p>
          <p className="text-secondary">
            AWS starts about an hour after the policy is added, and never for earlier days. If other AWS accounts send
            traffic through a NAT gateway (a shared VPC), the account that owns the NAT gateway adds the policy, and
            the part we can&apos;t match to an application uses our estimate.
          </p>
          <p className="font-medium">Without this, NAT costs stay our estimate.</p>
        </section>
      </div>
    </Card>
  )
}
