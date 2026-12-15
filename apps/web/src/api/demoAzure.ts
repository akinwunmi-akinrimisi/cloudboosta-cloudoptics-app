// Canned Azure setup and access check for the demo (DemoApi). Nothing here talks to Azure.

import type {
  AzureConnection,
  AzureConnectionCreate,
  AzureConnectionSetup,
  AzurePlanStep,
  AzureSignInPick,
  AzureSignInPlan,
  PermissionCheck,
} from './types'

const DEMO_CLIENT_ID = '00000000-0000-4000-8000-00000000c0de'

export function demoAzureConnection(id: string, body: AzureConnectionCreate): AzureConnection {
  const scope =
    body.scopeType === 'billing_account'
      ? `/providers/Microsoft.Billing/billingAccounts/${body.billingAccountId ?? ''}`
      : `/subscriptions/${body.subscriptionIds[0] ?? ''}`
  return {
    id,
    provider: 'azure',
    status: 'pending',
    directoryId: body.directoryId,
    scopeType: body.scopeType,
    scope,
    subscriptionIds: [...body.subscriptionIds],
    billingAccountId: body.billingAccountId,
    storageAccount: body.storageAccount,
    container: body.container,
    exportPath: body.exportPath,
    permissionChecks: [],
    lastError: null,
    lastValidatedAt: null,
    createdAt: new Date().toISOString(),
  }
}

/** A new ownership code, as the API makes one for each connect and reconnect. */
export function demoOwnershipCode(): string {
  const hex = Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, '0')).join('')
  return `co-${hex}`
}

export function demoAzureSetup(conn: AzureConnection, code = 'co-demo0000000000000000'): AzureConnectionSetup {
  const storageScope = `/subscriptions/${conn.subscriptionIds[0] ?? '<subscription-id>'}/resourceGroups/<resource-group>/providers/Microsoft.Storage/storageAccounts/${conn.storageAccount}`
  return {
    connection: structuredClone(conn),
    clientId: DEMO_CLIENT_ID,
    consentUrl: `https://login.microsoftonline.com/${conn.directoryId}/adminconsent?client_id=${DEMO_CLIENT_ID}`,
    ownershipTag: 'cloudoptics-verify',
    ownershipCode: code,
    roleAssignmentCommand: [
      `SP=$(az ad sp show --id ${DEMO_CLIENT_ID} --query id -o tsv)`,
      `az role assignment create --assignee-object-id "$SP" --assignee-principal-type ServicePrincipal \\`,
      `  --role "Reader" --scope "${conn.scope}"`,
      `az role assignment create --assignee-object-id "$SP" --assignee-principal-type ServicePrincipal \\`,
      `  --role "Cost Management Reader" --scope "${conn.scope}"`,
      `az role assignment create --assignee-object-id "$SP" --assignee-principal-type ServicePrincipal \\`,
      `  --role "Storage Blob Data Reader" --scope "${storageScope}/blobServices/default/containers/${conn.container}"`,
      `az tag update --resource-id "${storageScope}" --operation Merge --tags cloudoptics-verify=${code}`,
    ].join('\n'),
    portalRoleSteps: [
      'In the Azure portal, open the subscription and choose Access control (IAM).',
      'Choose Add, then Add role assignment.',
      'Pick Reader, then Members, Select members, and search for Cloudoptics.',
      'Choose Review + assign. Repeat for Cost Management Reader.',
      `Open the storage account ${conn.storageAccount} and assign Storage Blob Data Reader the same way.`,
    ],
    exportPortalUrl: 'https://portal.azure.com/#view/Microsoft_Azure_CostManagement/Menu/~/exports',
    exportSteps: [
      'In Cost Management, choose Exports, then Create.',
      'Pick the template "Cost and usage (FOCUS)" and a daily export of month-to-date costs.',
      `Choose storage account ${conn.storageAccount}, container ${conn.container}${conn.exportPath ? ` and directory ${conn.exportPath}` : ''}.`,
      'Choose Parquet or CSV, then Review + create.',
    ],
  }
}

export const DEMO_AZURE_CHECKS: PermissionCheck[] = [
  { id: 'consent', label: 'Admin consent', status: 'ok', message: 'Cloudoptics can sign in to your directory.', hint: null },
  { id: 'reader', label: 'Reader role', status: 'ok', message: 'Resources readable.', hint: null },
  { id: 'cost_reader', label: 'Cost Management Reader role', status: 'ok', message: 'Cost data readable.', hint: null },
  { id: 'export', label: 'Find the FOCUS cost export', status: 'ok', message: 'Found a daily FOCUS export.', hint: null },
  {
    id: 'ownership',
    label: 'Prove the storage account is yours',
    status: 'ok',
    message: 'The storage account carries your code.',
    hint: null,
  },
  { id: 'blob_reader', label: 'Read the export container', status: 'ok', message: 'Container readable.', hint: null },
  {
    id: 'export_data',
    label: 'First export file',
    status: 'warning',
    message: 'No export file yet; the first run usually arrives within a day.',
    hint: 'We will check again automatically.',
  },
]

/** The demo's plan for "Connect Azure": the same steps, names and order as the API's. */
export function demoAzurePlan(
  pick: AzureSignInPick,
  deployUrl: string,
): AzureSignInPlan {
  const sub = pick.subscriptionId
  const billing = pick.scopeType === 'billing_account' && pick.billingAccountId ? pick.billingAccountId : null
  const scope = billing ? `/providers/Microsoft.Billing/billingAccounts/${billing}` : `/subscriptions/${sub}`
  const storageAccount = `co${sub.replace(/-/g, '').slice(0, 22)}`
  const rg = `/subscriptions/${sub}/resourceGroups/cloudoptics`
  const storage = `${rg}/providers/Microsoft.Storage/storageAccounts/${storageAccount}`
  const container = `${storage}/blobServices/default/containers/cloudoptics`
  const exportId = `${scope}/providers/Microsoft.CostManagement/exports/cloudoptics-focus`
  const steps: AzurePlanStep[] = billing
    ? [{ id: 'role_billing', label: 'Billing account reader role for Cloudoptics', target: scope }]
    : [
        { id: 'role_reader', label: 'Reader role for Cloudoptics', target: scope },
        { id: 'role_cost_reader', label: 'Cost Management Reader role for Cloudoptics', target: scope },
      ]
  steps.push(
    {
      id: 'provider',
      label: 'Allow Cost Management exports',
      target: `/subscriptions/${sub}/providers/Microsoft.CostManagementExports`,
    },
    { id: 'resource_group', label: 'Resource group cloudoptics', target: rg },
    { id: 'storage', label: `Storage account ${storageAccount} (HTTPS only, no public access)`, target: storage },
    { id: 'container', label: 'Private container cloudoptics', target: container },
  )
  if (billing) steps.push({ id: 'role_reader', label: 'Reader role for Cloudoptics', target: storage })
  steps.push(
    { id: 'role_blob_reader', label: 'Storage Blob Data Reader role for Cloudoptics', target: container },
    { id: 'tag', label: 'Tag cloudoptics-verify on the storage account', target: storage },
    { id: 'export', label: 'Daily FOCUS cost export cloudoptics-focus', target: exportId },
    { id: 'run', label: 'Run the export once now', target: exportId },
  )
  return {
    scope,
    scopeType: billing ? 'billing_account' : 'subscription',
    subscriptionId: sub,
    billingAccountId: billing,
    location: 'westeurope',
    principalId: '00000000-0000-4000-8000-0000000000aa',
    resourceGroup: 'cloudoptics',
    storageAccount,
    container: 'cloudoptics',
    exportName: 'cloudoptics-focus',
    steps,
    needs:
      'Sign in as an Owner of the subscription, or a Contributor who is also User Access Administrator or Role Based Access Control Administrator.',
    deployUrl,
  }
}

export const DEMO_AZURE_SCOPES = {
  subscriptions: [
    { id: '3f1c2d3e-4b5a-4c6d-8e7f-901a2b3c4d5e', name: 'Production', state: 'Enabled' },
    { id: '6a7b8c9d-0e1f-4a2b-8c3d-4e5f6a7b8c9d', name: 'Staging', state: 'Enabled' },
  ],
  billingAccounts: [{ id: '7898901', name: 'Demo Enterprise Agreement', agreement: 'EnterpriseAgreement', supported: true }],
}
