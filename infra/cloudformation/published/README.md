# Published templates

The copies customers can get today: the site serves these under `/cfn` and the security page and
the app's "What Cloudoptics can read" panel describe them (`apps/site/scripts`). A template in
`infra/cloudformation` that is newer is merged but not yet published.

| File | Version | Published |
|---|---|---|
| `cloudoptics-access.yaml` | 2.2.0 | yes |
| `resource-role.yaml` | 1.1.0 | yes |
| `resource-stackset.yaml` | 1.1.0 | yes |

Publishing a new version (owner action O1 for access 2.3.0, resource role 1.2.0):

1. The owner uploads the new templates to the hosted bucket (`infra/aws/bootstrap.py`), so
   `CLOUDOPTICS_CFN_ACCESS_TEMPLATE_URL` and `CLOUDOPTICS_CFN_RESOURCE_TEMPLATE_URL` serve them.
2. Copy the three files from `infra/cloudformation` over these, run
   `pnpm --filter @cloudoptics/site permissions` and commit `apps/web/src/data/permissions.json`.
3. Set `CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED` to the new version (2.3.0). Until then the app
   shows 2.2.0 as the latest version and offers no update that needs 2.3.0.
