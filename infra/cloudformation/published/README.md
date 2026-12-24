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

## Publishing a new version (owner action O1: access 2.3.0, resource role 1.2.0)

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
| 3 | Owner, right after step 2 | Set `CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED=2.3.0` on the API and worker, restart them | The app shows 2.3.0 as the latest version; 2.2.0 stacks in workspaces with deployment advice on and the map on are offered the optional update, which now applies 2.3.0 |

Between steps 1 and 2 the pages describe more permissions than a quick-create stack gets (2.3.0 is
2.2.0 plus the map role's scaling reads), the safe direction; keep that window to minutes.

The site tests read the version from these files, so step 1 needs no test change.
