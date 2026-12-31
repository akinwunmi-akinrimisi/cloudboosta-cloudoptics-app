# Published templates

The copies customers can get today. Everything customer-facing uses these, never a newer file in
`infra/cloudformation` (that one is merged but not yet published):

- the hosted bucket: `infra/aws/bootstrap.py` uploads these, and the quick-create links and the
  stack Update URL (`CLOUDOPTICS_CFN_ACCESS_TEMPLATE_URL`, `CLOUDOPTICS_CFN_RESOURCE_TEMPLATE_URL`)
  point there;
- the site: `/cfn/*` downloads (`apps/site/scripts/copy-templates.mjs`), the security page and
  the app's "What Cloudoptics can read" panel (`apps/site/scripts/build-permissions.mjs`,
  committed as `apps/web/src/data/permissions.json`);
- the app's version number and update offers, through `CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED`.

| File | Version |
|---|---|
| `cloudoptics-access.yaml` | 2.3.0 |
| `resource-role.yaml` | 1.2.0 |
| `resource-stackset.yaml` | 1.2.0 |

**Merged, not yet published: access 2.4.0** (PRD v2 GRD, ADR-026). It adds one read to the billing
role, `budgets:DescribeBudgetActionsForAccount`, so the guardrail check can count budget actions,
and its `ExternalId` parameter now says it is unique to the connection (#257); nothing else
changes (the resource role and StackSet stay 1.2.0). Publishing it is an owner
action: the same three steps below, with 2.4.0 in place of 2.3.0. Until then the guardrail check
reads budgets and alerts only, and the app offers no 2.4.0 update. `permissions.yaml` lists the new
read with `since: "2.4.0"`, so the pages leave it out until step 1. The check itself stays off
until a reviewed PR sets `CLOUDOPTICS_GUARDRAIL_CHECK` to `"true"` in `infra/digitalocean/app.yaml`
after step 3, applied by Staging setup like the published version.

`billing-role.yaml` (1.0.0, the billing-only stack) has no copy here: the site's `/cfn` and the
bucket serve the file in `infra/cloudformation` itself (`copy-templates.mjs`, `bootstrap.py`). A
change to it, such as #257's `ExternalId` description, goes live at the next site deploy and
Staging setup run, with no publication step.

## Publishing a new version (the owner action; last done for access 2.3.0, resource role 1.2.0, O1)

**The order is mandatory, and the three steps belong in one sitting.** Any other order leaves a
window where customers see one version and get another:

- the setting raised before the bucket holds the template: the Update button applies the old
  hosted copy, the stack reports the old version, and the "update available" banner never clears
  (the owner test T11 failure);
- the bucket updated before the pages: quick-create gives 2.3.0 while the security page and the
  app panel still list 2.2.0's permissions;
- the site deployed alone: `/cfn` serves 2.3.0 while the app says 2.2.0.

| Step | Who | What | What changes, and when |
|---|---|---|---|
| 1 | Developer, reviewed PR | Copy the three files from `infra/cloudformation` over these, run `pnpm --filter @cloudoptics/site permissions`, commit `apps/web/src/data/permissions.json` and this table | Nothing until it deploys. On deploy: `/cfn` downloads, the security page and the app panel show 2.3.0 and the scaling reads. The bucket, the quick-create links, the Update URL and the app's version number are still 2.2.0 |
| 2 | Owner, right after step 1 deploys | Run Staging setup (`staging-setup.yml`, `infra/aws/bootstrap.py`); it uploads these copies | The bucket serves 2.3.0: new quick-create stacks are 2.3.0 and report it (shown as up to date). The app still offers no update to existing stacks |
| 3 | Developer PR, then the owner reruns Staging setup | A reviewed PR raises `CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED` in `infra/digitalocean/app.yaml` and the `access_template_published` default in `apps/api/src/cloudoptics/platform/settings.py` together (`test_access_template_published` fails if they differ, or if either is newer than this folder); the owner then reruns Staging setup, which uploads these copies again and applies the spec. Do not set the variable in the DigitalOcean console: the next Staging setup run puts back the `app.yaml` value | The app shows the new version as the latest; older stacks are offered the update the API's rules allow (for 2.3.0: 2.2.0 stacks with deployment advice and the map on get the optional update) |

Between steps 1 and 2 the pages describe more permissions than a quick-create stack gets (2.3.0 is
2.2.0 plus the map role's scaling reads), the safe direction; keep that window to minutes.

The site tests read the version from these files, so step 1 needs no test change.
