# Cost map stage 1 on AWS (role and discovery) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A customer can turn on a separate, opt-in, read-only AWS role (`CloudopticsMapReader`). Cloudoptics proves the role works, then discovers the customer's resources every day into immutable snapshots, recording exactly what it could and couldn't see. Google Cloud, Azure and DigitalOcean are shown as "Incoming feature", so the product is AWS end to end.

**Architecture:**
- The CloudFormation template moves to 2.1.0 and adds `EnableApplicationMap` (default `"false"`) and a conditional `MapRole`.
- The stack callback reports the flag, and the connection's validation proves the role with one `DescribeVpcs`.
- A new `cloudoptics.costmap` package holds:
  - pure collectors (one boto3 client in, `MapNodeRecord`s and coverage out);
  - an orchestrator that assumes the role per account and scans Regions four at a time;
  - Procrastinate jobs on queue `costmap`;
  - three API routes.
- Storage is `map_snapshot` and `map_node` (migration 0053) with forced RLS. Edges, grouping and cost come in stage 2 onwards.

**Tech Stack:** FastAPI, SQLAlchemy async (text SQL), Procrastinate, boto3/botocore (`Stubber` in tests), Alembic, PostgreSQL RLS, React/Vite/TanStack, Vitest.

**Spec:** `docs/adr/023-aws-application-cost-map.md` (§1 Discovery, §2 Map role and opt-in, §8 Data model, §9 Jobs and API, §11 What we couldn't see, §12 Test plan, §13 row S1). Product context: `docs/15_prd_v2.md` spec MAP, AC1 and AC8.

## Global Constraints

- **Advisory only (AC8).** No collector, job or route may call a mutating AWS API. A test hook fails on any operation not in `cloudoptics/costmap/permissions.py`.
- **Never call:**
  - `lambda:ListFunctions`, `lambda:GetFunction*`;
  - `ecs:DescribeTaskDefinition`;
  - `ec2:DescribeInstanceAttribute`, `ec2:DescribeLaunchTemplateVersions`, `ec2:GetLaunchTemplateData`;
  - `cloudfront:ListDistributions`, `cloudfront:GetDistribution*`;
  - `route53:ListResourceRecordSets`;
  - `sns:ListSubscriptions*`;
  - `cloudformation:DescribeStacks`, `cloudformation:GetTemplate`;
  - `apigateway:GET` on `/apikeys*`.

  This is founder decision Q2 = no, 15 Dec 2026.
- **Allow-listed attributes only.** `map_node.attrs` keeps only the fields named in ADR §1 "What we keep". In particular, RDS `MasterUsername` is dropped, and SQS keeps only `QueueArn` and `RedrivePolicy`.
- **EC2 page sizes.** Every EC2 `Describe*` call that accepts `MaxResults` passes `MaxResults` (the larger token bucket). Clients use `connectors.aws.CLIENT_CONFIG` (adaptive retries, 8 attempts).
- **Concurrency.** Four Regions at a time per account, as the inventory scanner does (`REGIONS_PER_ACCOUNT`).
- **Role details.**
  - Role name: `CloudopticsMapReader`.
  - Session name: `session_name(tenant_id, "map")`.
  - Trust: the same principal and External ID as the other roles.
  - `MaxSessionDuration: 3600`.
- **Template.** Version `"2.1.0"`. The parameter is `EnableApplicationMap` (`AllowedValues: ["true", "false"]`, `Default: "false"`), and the condition is `MapEnabled`.
- **Every new table** has `tenant_id`, `ENABLE` and `FORCE ROW LEVEL SECURITY`, and the policy `tenant_isolation USING/WITH CHECK (tenant_id = app_current_tenant())`. A `scheduler_read` policy is added only where a sweep needs it. Every new table is also added to `privacy/deletion.py` `TABLES`.
- **Discovery schedule.** `costmap.poll` runs on cron `"23 3 * * *"`, queue `"costmap"`. Refresh uses `defer_once` keyed `f"costmap:{connection_id}"`.
- **Retention.** Keep the last 3 snapshots per connection.
- **`collector_version`** is `"s1.0"`.
- **Copy rules.** Plain words, no "FinOps" or "anomaly". A check that could not run says "couldn't check", never "missing".
- **Incoming providers.** Google Cloud, Azure and DigitalOcean show the badge text **"Incoming feature"**. Existing connections to them keep working and stay visible.

## Review Focus

1. **The map role is removed after it worked** (the stack is updated to `false`, or someone deletes the role). Expected: the next discovery gets AccessDenied on assume, `map_access` becomes `lost`, the snapshot is `failed` with coverage `accounts.<id> = "no_map_role"`, and billing health is unchanged. Test in Task 7: `test_discovery_marks_map_lost_when_role_disappears`.
2. **One service is denied** (an SCP blocks `eks:*`). Expected: the snapshot is `partial`, `coverage.calls["eks:ListClusters"][region] == "denied"`, and the other services' nodes are stored. Test in Task 4: `test_denied_call_is_recorded_and_others_continue`.
3. **More than one page of results** (`NextToken` or `Marker`). Expected: every page is collected. Tests in Tasks 4 and 5: `test_paginates_*`.
4. **A stack on the older 2.0.4 template sends a callback without `mapEnabled`.** Expected: `map_access` is unchanged and the callback still succeeds. Test in Task 3: `test_callback_without_map_flag_leaves_map_access`.
5. **An empty account or Region** (no VPCs beyond the default, no instances). Expected: the snapshot is `succeeded` with the nodes that exist, never `failed`. Test in Task 7: `test_empty_region_succeeds`.

---

## File Structure

| File | Responsibility |
|---|---|
| `infra/cloudformation/cloudoptics-access.yaml` (+ `apps/site/public/cfn/` copy) | 2.1.0: parameter, condition, `MapRole`, callback flag, output |
| `infra/cloudformation/resource-role.yaml`, `resource-stackset.yaml` | Same parameter and `MapRole` for member accounts; the StackSet passes the flag on |
| `docs/aws-map-permissions.md` | Every allowed map action with its Service Authorization Reference link |
| `apps/api/src/cloudoptics/costmap/__init__.py` | Package docstring |
| `costmap/permissions.py` | `MAP_ACTIONS`, the single Python source of allowed IAM actions; `OPERATION_ACTION` (botocore op to IAM action) |
| `costmap/model.py` | `MapNodeRecord`, `Coverage`, `Collected`, `node_id()`, `keep()` |
| `costmap/collectors/network.py` | EC2/VPC collector |
| `costmap/collectors/compute.py` | ELBv2, ECS, EKS, Lambda event source mappings |
| `costmap/collectors/data.py` | RDS, ElastiCache, DynamoDB, SQS, SNS topics, API Gateway (per Region) |
| `costmap/collectors/account.py` | Once per account: S3, Route 53 zones, CloudFormation stacks, tag:GetResources, AppRegistry applications, Resource Explorer counts |
| `costmap/discovery.py` | `discover_connection()`: Region choice, assume, run collectors, store snapshot, retention |
| `costmap/access.py` | `check_map_access()` used by validation; `map_role_arn()` |
| `costmap/jobs.py` | `costmap.discover`, `costmap.poll`, `defer_discover()` |
| `costmap/routes.py` | `POST .../connections/{c}/map/enable`, `POST .../map/refresh`, `GET .../map/coverage` |
| `apps/api/migrations/versions/0053_costmap_snapshots.py` | `map_snapshot`, `map_node`, plus `cloud_connection.map_access` and `map_checked_at` |
| `apps/web/src/pages/Applications.tsx` (+ api client, router, nav) | Opt-in screen, status per AWS connection, discovery summary, "What we couldn't see" |
| `apps/web/src/lib/providers.ts`, `pages/connect/providers.tsx`, etc. | "Incoming feature" (PR A) |

Two PRs: **PR A** (Task 1, "Incoming feature") ships first and stands alone. **PR B** covers Tasks 2–9 (stage 1).

---

### Task 1 (PR A): Label Google Cloud, Azure and DigitalOcean "Incoming feature"

**Files:**
- Modify: `apps/web/src/lib/providers.ts` (add `INCOMING_PROVIDERS`, `isIncoming()`)
- Modify: `apps/web/src/pages/connect/providers.tsx` (`ConnectProvider.incoming`)
- Modify: `apps/web/src/pages/Onboarding.tsx` (the picker around line 668), `apps/web/src/pages/ConnectInvite.tsx`, `apps/web/src/pages/Settings.tsx` (wherever a new cloud can be chosen)
- Modify: `apps/site/src/**` pages that offer connecting Google Cloud, Azure or DigitalOcean (badge text only)
- Test: `apps/web/src/lib/providers.test.ts`, `apps/web/src/pages/Onboarding.test.tsx` (or the existing file covering the picker)

**Interfaces:**
- Produces: `export const INCOMING_PROVIDERS: readonly Provider[] = ['gcp', 'azure', 'digitalocean']` and `export function isIncoming(p: Provider): boolean`.

- [ ] **Step 1: Write the failing tests.**
  - `isIncoming('aws') === false`, and `isIncoming('gcp')`, `isIncoming('azure')` and `isIncoming('digitalocean')` are all `true`.
  - The picker renders three cards with the text "Incoming feature". Each of these radios is `disabled`, and selecting one is impossible: clicking leaves AWS selected and still shows the AWS connect step.
  - An existing healthy Google Cloud connection still renders on the Connections/Settings list with no "Incoming" badge, so existing data is not hidden.
- [ ] **Step 2: Run** `pnpm --filter web test -- providers Onboarding`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Add `incoming?: boolean` to `ConnectProvider`, set from `isIncoming(id)`.
  - Incoming cards render a disabled radio, `aria-disabled="true"`, the description line, and a badge "Incoming feature".
  - The connect-invite cloud choice offers AWS only, with the others shown as incoming.
  - The site shows the same badge text wherever it lists those clouds as connectable.
- [ ] **Step 4: Run** `pnpm --filter web test && pnpm --filter web lint && pnpm --filter web typecheck`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(web): label Google Cloud, Azure and DigitalOcean as an incoming feature`.

---

### Task 2: Template 2.1.0 with the opt-in map role, and its CI guards

**Files:**
- Modify: `infra/cloudformation/cloudoptics-access.yaml`:
  - `Metadata` version and the parameter group (add `EnableApplicationMap` in its own group "Application map (optional)");
  - `Parameters`, new `Conditions`;
  - new `MapRole` resource, with `DependsOn: CleanUp` like `ResourceRole`;
  - `Setup` property `MapEnabled: !Ref EnableApplicationMap`;
  - the callback body field `"mapEnabled": props.get("MapEnabled") == "true"`;
  - `ensure_stackset` params (add `{"ParameterKey": "EnableApplicationMap", "ParameterValue": props.get("MapEnabled", "false")}`);
  - version `"2.1.0"` in all three places;
  - output `MapRoleArn` with `Condition: MapEnabled`.
- Modify: `infra/cloudformation/resource-role.yaml`: the same parameter and `MapRole`, with policy statements identical to the access template.
- Copy: both files to `apps/site/public/cfn/` (they must stay byte-identical; an existing test may already enforce this).
- Modify: the backend constant for the latest template version and the template URL (find with `grep -rn '"2.0.4"' apps/api/src apps/web/src`), so "update your stack" prompts point to 2.1.0.
- Create: `docs/aws-map-permissions.md`: a table with one row per allowed action, its access level, and its Service Authorization Reference link (`https://docs.aws.amazon.com/service-authorization/latest/reference/list_<service>.html`), plus the deny list with the reason for each line.
- Create: `apps/api/src/cloudoptics/costmap/__init__.py`, `costmap/permissions.py`
- Test: `apps/api/tests/test_cfn_map_role.py`

**Interfaces:**
- Produces:
  - `costmap.permissions.MAP_ACTIONS: frozenset[str]`: exactly the Allow actions of `cloudoptics-map-read` (statements `NetworkAndCompute`, `DataStoresConfigurationOnly`, `GroupingSignals`; `apigateway:GET` is listed once).
  - `MAP_DENIED: frozenset[str]`: the deny patterns.
  - `OPERATION_ACTION: dict[tuple[str, str], str]`: (boto3 service name, botocore operation name) to IAM action. Special cases:
    - `("s3","ListBuckets") -> "s3:ListAllMyBuckets"`;
    - every apigateway and apigatewayv2 GET operation -> `"apigateway:GET"`;
    - `("servicecatalog-appregistry","ListApplications") -> "servicecatalog:ListApplications"`;
    - `("resource-explorer-2", "ListResources") -> "resource-explorer-2:ListResources"`.

- [ ] **Step 1: Write the failing tests** in `test_cfn_map_role.py`. Load the YAML with the CloudFormation-tag-aware loader that `tests/test_cloudformation.py` already uses.
  - `test_parameter_defaults_to_off`: `EnableApplicationMap.Default == "false"` and `AllowedValues == ["true","false"]`, in both templates.
  - `test_map_role_is_conditional_and_named`: `MapRole.Condition == "MapEnabled"`, `RoleName == "CloudopticsMapReader"`, `MaxSessionDuration == 3600`, and the trust is identical to `ResourceRole`'s trust.
  - `test_map_policy_matches_everywhere`: the `cloudoptics-map-read` statements are equal across the access template, the site copy and `resource-role.yaml`.
  - `test_allow_list_equals_permissions_module`: the union of Allow actions equals `MAP_ACTIONS`.
  - `test_no_allowed_action_matches_a_deny`: no action in `MAP_ACTIONS` is matched by any `MAP_DENIED` pattern (`fnmatch`, case-insensitive).
  - `test_no_wildcard_verbs_in_allow`: no Allow action contains `*`.
  - `test_every_action_is_documented`: every `MAP_ACTIONS` entry appears in `docs/aws-map-permissions.md`.
  - `test_never_called_actions_are_denied`: every action in the Global Constraints "never call" list is covered by a deny pattern.
  - `test_version_is_2_1_0`: the Metadata, the Setup `TemplateVersion` and the Outputs `TemplateVersion` all equal `"2.1.0"`.
  - `test_callback_reports_map_flag`: the inline setup source contains `"mapEnabled":`, and the StackSet params include `EnableApplicationMap`.
- [ ] **Step 2: Run** `cd apps/api && uv run pytest tests/test_cfn_map_role.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement the template changes, the permissions module and the docs file.** Policy statements are verbatim from ADR §2 "Proposed policy". Also update existing CFN tests that pin `"2.0.4"`.
- [ ] **Step 4: Run** `uv run pytest tests/test_cfn_map_role.py tests/test_cloudformation.py -v` and the repo's `cfn-lint` CI command (see `.github/workflows`). Expected: PASS.
- [ ] **Step 5: Commit** `feat(cfn): template 2.1.0 with the opt-in application map role`.

---

### Task 3: Migration 0053, the callback flag, and the map access check

**Files:**
- Create: `apps/api/migrations/versions/0053_costmap_snapshots.py` (`down_revision = "0052"`). Follow 0051's style (`run_sql`, `APP_ROLE`).
- Create: `apps/api/src/cloudoptics/costmap/access.py`
- Modify:
  - `connectors/access.py`: `StackCallback.map_enabled: bool | None = None`, applied in `stack_callback`;
  - `connectors/service.py`: `run_validation` calls `check_map_access` after a non-failed billing validation;
  - `connectors/aws.py`: `MAP_ROLE_NAME = "CloudopticsMapReader"`, `map_role_arn(account_id: str) -> str`, and `access_quick_create_url(..., enable_map: bool = False)` adding `param_EnableApplicationMap=true`;
  - the connection API model and serializer (`mapAccess` field);
  - `privacy/deletion.py` `TABLES`.
- Test: `apps/api/tests/test_costmap_access.py`

**Schema (verbatim intent, ADR §8):**

```sql
ALTER TABLE cloud_connection
  ADD COLUMN map_access text NOT NULL DEFAULT 'off'
    CHECK (map_access IN ('off','requested','on','lost')),
  ADD COLUMN map_checked_at timestamptz;

CREATE TABLE map_snapshot (
  id uuid PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connection_id uuid NOT NULL REFERENCES cloud_connection(id) ON DELETE CASCADE,
  started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
  status text NOT NULL CHECK (status IN ('running','succeeded','partial','failed')),
  regions text[] NOT NULL DEFAULT '{}', coverage jsonb NOT NULL DEFAULT '{}',
  node_count integer NOT NULL DEFAULT 0, collector_version text NOT NULL,
  UNIQUE (tenant_id, id));
CREATE INDEX ON map_snapshot (tenant_id, connection_id, started_at DESC);

CREATE TABLE map_node (
  tenant_id uuid NOT NULL, snapshot_id uuid NOT NULL,
  node_id text NOT NULL, kind text NOT NULL, arn text, native_id text NOT NULL,
  account_id char(12) NOT NULL, region text, az text, vpc_id text, subnet_id text,
  name text, tags jsonb NOT NULL DEFAULT '{}', cfn_stack text, attrs jsonb NOT NULL DEFAULT '{}',
  PRIMARY KEY (snapshot_id, node_id),
  FOREIGN KEY (tenant_id, snapshot_id) REFERENCES map_snapshot (tenant_id, id) ON DELETE CASCADE);
```

Both tables get RLS as in Global Constraints, plus `GRANT SELECT, INSERT, UPDATE, DELETE` to the app role. `map_snapshot` also gets `scheduler_read`, because `costmap.poll` lists connections (`cloud_connection` already has its own).

**Interfaces:**
- Produces:
  - `costmap.access.check_map_access(open_session: Callable[[], AssumedSession]) -> Check`. `Check` is the existing `connectors.validation.Check`, with id `"map_role"` and label `"Read your architecture"`.
  - `async def apply_map_check(session, connection_id, check: Check, previous: str) -> str`, which returns the new `map_access`.
  - `aws.map_role_arn(account_id) -> f"arn:aws:iam::{account_id}:role/CloudopticsMapReader"`.

**Rules:**
- **Callback.**
  - `map_enabled is True` and the current value is in (`off`, `lost`): set `requested`.
  - `map_enabled is False`: set `off`, and audit `connection.map_turned_off`.
  - `None`: no change.
- **Validation.** The check runs only when `map_access` is in (`requested`, `on`) and the billing result is not `failed`.
  - Success (`ec2.describe_vpcs(MaxResults=5)` in `us-east-1` on the assumed map session): `on`.
  - AccessDenied, NoSuchEntity or any assume failure: `lost` if the value was `on`, otherwise it stays `requested`.
  - In every case set `map_checked_at = now()`.
  - The map check **never** changes the connection's overall `status` or `health`.
  - When the value flips to `on`, call `costmap.jobs.defer_discover` (Task 7). Import it lazily, as `inventory/jobs.py` does with metrics.

- [ ] **Step 1: Write the failing tests:**
  - `test_callback_with_map_flag_requests_map`;
  - `test_callback_false_turns_map_off_and_audits`;
  - `test_callback_without_map_flag_leaves_map_access` (Review Focus 4);
  - `test_validation_turns_map_on_when_describe_vpcs_works`: use `fake_aws` with `ec2=FakeClient(describe_vpcs={"Vpcs": []})` and assert the stored `map_access == 'on'`;
  - `test_validation_keeps_requested_when_role_missing`: assume raises `client_error("AccessDenied","AssumeRole")`, so the value stays `requested`, and the `map_role` check has status `error` and fix text "Update the Cloudoptics stack and set EnableApplicationMap to true.";
  - `test_validation_marks_lost_and_keeps_billing_health`: previous value `on`, the assume fails, so the value becomes `lost` and the connection's status is still `healthy`;
  - `test_quick_create_url_carries_map_param`;
  - `test_map_tables_isolated`: rely on `test_cross_tenant` and `test_rls_lint`, and run them.
- [ ] **Step 2: Run** `uv run pytest tests/test_costmap_access.py tests/test_cross_tenant.py tests/test_rls_lint.py -v`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** the migration, callback, check, URL parameter, deletion `TABLES` entries and API field.
- [ ] **Step 4: Run** `uv run alembic upgrade head` against the test DB (as in conftest), then the same pytest command plus `tests/test_access_stack.py tests/test_validation.py tests/test_data_deletion.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(costmap): map access column, callback flag and role check (migration 0053)`.

---

### Task 4: The collector model, and the network and compute collectors

**Files:**
- Create: `costmap/model.py`, `costmap/collectors/__init__.py`, `costmap/collectors/network.py`, `costmap/collectors/compute.py`
- Create: `apps/api/tests/costmap_stub.py` (the helper below) and `apps/api/tests/fixtures/aws_map/*.json` (documented response shapes)
- Test: `apps/api/tests/test_costmap_collectors_network.py`

**Interfaces:**
- Produces, in `model.py`:

```python
Coverage = Literal["ok", "denied", "throttled", "error", "not_called", "not_available"]

@dataclass(frozen=True)
class MapNodeRecord:
    node_id: str; kind: str; native_id: str; account_id: str
    region: str | None = None; arn: str | None = None; az: str | None = None
    vpc_id: str | None = None; subnet_id: str | None = None; name: str | None = None
    tags: dict[str, str] = field(default_factory=dict); cfn_stack: str | None = None
    attrs: dict[str, Any] = field(default_factory=dict)

@dataclass
class Collected:
    nodes: list[MapNodeRecord] = field(default_factory=list)
    # "ec2:DescribeVpcs" -> Coverage, one Region per Collected
    calls: dict[str, Coverage] = field(default_factory=dict)
    def extend(self, other: "Collected") -> None: ...

def node_id(account_id: str, region: str | None, native_id: str) -> str  # f"{account}:{region or 'global'}:{native}"
def keep(item: dict[str, Any], fields: Iterable[str]) -> dict[str, Any]  # allow-list copy, drops None
def paged(collected: Collected, action: str, fn: Callable[..., dict], key: str, token_in: str, token_out: str, **kw) -> list[dict]
    # follows NextToken/Marker; on ClientError records denied (AccessDenied*, UnauthorizedOperation),
    # throttled (Throttling*, RequestLimitExceeded) or error; returns what it got; never raises ClientError
```

- `KINDS: frozenset[str]` holds:
  - the ADR §3 node kinds;
  - group kinds: `vpc`, `az`, `subnet`;
  - raw kinds for stage 2: `route_table`, `security_group`, `eni`, `eigw`, `vpc_peering`, `tgw_attachment`, `listener`, `listener_rule`, `event_source_mapping`, `db_subnet_group`, `cache_subnet_group`, `cfn_stack`, `aws_application`, `elastic_ip`.

  Every record's kind must be in `KINDS`.
- `network.collect(ec2, *, account_id: str, region: str) -> Collected` covers all the ADR §1 EC2/VPC calls.
  - Route tables keep `routes` (destination plus target id fields only) and `associations` (subnet id, main flag).
  - Security groups keep their rules from `DescribeSecurityGroupRules`: protocol, ports, CIDRs, referenced group id, and egress flag.
  - ENIs keep `interfaceType`, `requesterManaged`, `attachment.instanceId`, `subnetId`, `vpcId`, `groups`, and `privateIpAddress`.
- `compute.collect(clients: Mapping[str, Any], *, account_id: str, region: str) -> Collected`, with keys `elbv2`, `ecs`, `eks`, `lambda`. It covers the ELBv2, ECS, EKS and `ListEventSourceMappings` calls of ADR §1.
- Test helper `costmap_stub.py`:
  - `def stubbed(service: str, region: str = "us-east-1") -> tuple[Any, Stubber]` builds a real `boto3.client` with dummy credentials and attaches a `before-call` handler. The handler raises `AssertionError` when `OPERATION_ACTION[(service, op)]` is missing from `MAP_ACTIONS`. This is the allow-list hook; ADR §12 calls it an AC8 guard.

- [ ] **Step 1: Write the failing tests**, with `Stubber` and fixture JSON copying the documented shapes:
  - `test_subnets_vpcs_and_route_tables_become_nodes` (exact kinds, `vpc_id`/`subnet_id`/`az` set, routes kept);
  - `test_eni_keeps_interface_type_and_owner`;
  - `test_instance_keeps_type_arch_subnet_sgs_and_drops_everything_else` (attrs keys equal an exact set);
  - `test_ec2_calls_pass_max_results` (Stubber `expected_params` include `MaxResults`);
  - `test_paginates_describe_instances` (two pages via `NextToken`, all instances returned; Review Focus 3);
  - `test_denied_call_is_recorded_and_others_continue` (EKS `ListClusters` AccessDenied gives `calls["eks:ListClusters"] == "denied"`, while ELB nodes are still returned; Review Focus 2);
  - `test_target_health_targets_kept`;
  - `test_ecs_service_keeps_load_balancers_and_network_config`;
  - `test_event_source_mapping_kept`;
  - `test_allow_list_hook_rejects_unknown_operation` (calling `describe_instance_attribute` on a `stubbed("ec2")` client raises `AssertionError`).
- [ ] **Step 2: Run** `uv run pytest tests/test_costmap_collectors_network.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `model.py`, `network.py` and `compute.py`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(costmap): network and compute collectors`.

---

### Task 5: The data and serverless collectors (per Region)

**Files:**
- Create: `costmap/collectors/data.py`, plus fixtures
- Test: `apps/api/tests/test_costmap_collectors_data.py`

**Interfaces:**
- Consumes: `model.py` (Task 4), `costmap_stub.stubbed`.
- Produces: `data.collect(clients: Mapping[str, Any], *, account_id: str, region: str) -> Collected`, with keys `rds`, `elasticache`, `dynamodb`, `sqs`, `sns`, `apigateway`, `apigatewayv2`.
  - API Gateway uses only `get_rest_apis`, `get_vpc_links` (apigateway) and `get_apis` (apigatewayv2).
  - SQS uses `list_queues`, then `get_queue_attributes(AttributeNames=["QueueArn","RedrivePolicy"])`.

- [ ] **Step 1: Write the failing tests:**
  - `test_rds_drops_master_username` (`"MasterUsername" not in attrs`; keeps class, engine, `MultiAZ`, AZ, `SecondaryAvailabilityZone`, subnet group, SG ids, storage type);
  - `test_rds_cluster_and_subnet_groups`;
  - `test_elasticache_clusters_replication_groups_and_serverless`;
  - `test_dynamodb_keeps_billing_mode_size_indexes_stream`;
  - `test_sqs_requests_only_arn_and_redrive` (Stubber `expected_params` pins `AttributeNames`);
  - `test_sns_topics_only`;
  - `test_apigateway_list_paths_only`;
  - `test_paginates_rds_marker` (Review Focus 3).
- [ ] **Step 2: Run** `uv run pytest tests/test_costmap_collectors_data.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `data.py`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(costmap): data store and serverless collectors`.

---

### Task 6: The account-wide collectors (once per account)

**Files:**
- Create: `costmap/collectors/account.py`, plus fixtures
- Test: `apps/api/tests/test_costmap_collectors_account.py`

**Interfaces:**
- Produces: `account.collect(clients: Mapping[str, Any], *, account_id: str, regions: Sequence[str]) -> AccountCollected`.
  - The keys are `s3`, `route53`, `cloudformation_by_region` (a mapping from Region to client), `tagging_by_region`, `appregistry_by_region` and `resource_explorer` (a client in the stack Region).
  - `AccountCollected(Collected)` adds `stack_of: dict[str, str]` (physical resource id to stack name) and `uncovered: dict[str, int]` (Resource Explorer `resourceType` to count, for types no collector covers).
- **S3:** `list_buckets` with `BucketRegion`, and `get_bucket_tagging` per bucket (`NoSuchTagSet` means no tags). Buckets are kept only in the requested `regions`; the others are counted under `uncovered["s3:bucket (other Regions)"]`.
- **CloudFormation:** `list_stacks(StackStatusFilter=[...active statuses...])` and `list_stack_resources`. **No** `DescribeStacks`.
- **Tagging:** `tag:get_resources` gives a mapping from ARN to tags, which `discovery` merges into nodes.
- **AppRegistry:** `list_applications` and `get_application`, which become `aws_application` nodes.
- **Resource Explorer:** `list_resources` only, with no view argument. Any error (for example, no index) records `calls["resource-explorer-2:ListResources"] = "not_available"` and never fails the snapshot (real-account test T8).

- [ ] **Step 1: Write the failing tests:**
  - `test_buckets_outside_scanned_regions_are_counted_not_listed`;
  - `test_no_tag_set_means_empty_tags`;
  - `test_stack_resources_map_physical_ids_and_never_describe_stacks`;
  - `test_app_registry_applications_become_nodes`;
  - `test_resource_explorer_missing_index_is_not_available`;
  - `test_uncovered_types_counted` (types covered by collectors are excluded; the covered set is a constant in `account.py`).
- [ ] **Step 2: Run** `uv run pytest tests/test_costmap_collectors_account.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `account.py`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(costmap): account-wide collectors and Resource Explorer cross-check`.

---

### Task 7: Discovery orchestrator, snapshot storage and jobs

**Files:**
- Create: `costmap/discovery.py`, `costmap/jobs.py`
- Modify: `platform/jobs.py` (register the blueprint, `namespace="costmap"`); the worker's queue list, if queues are listed explicitly (check the worker command in `infra/` and `.do/`)
- Test: `apps/api/tests/test_costmap_discovery.py`

**Interfaces:**
- Consumes: Tasks 3–6.
- Produces:
  - `async def discover_connection(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> Literal["skipped","succeeded","partial","failed"]`;
  - `async def regions_to_scan(session, connection_id, enabled: Sequence[str]) -> list[str]`: Regions with cost in the last 35 days (from the bill table that carries a Region; find it with `grep -rn "region" apps/api/migrations/versions/*cost*`), plus `us-east-1`, kept only if enabled, sorted;
  - in `jobs.py`: `DISCOVER_TASK = "costmap:costmap.discover"` and `async def defer_discover(app, tenant_id: str, connection_id: str) -> None` (using `defer_once`, key `f"costmap:{connection_id}"`).

**Behaviour:**
- **Skips:** `skipped` (no snapshot written) unless `provider == 'aws'`, the status is usable (`inventory.scanner.USABLE`), and `map_access == 'on'`.
- **Per account** (from `scan_account_ids`):
  1. Assume `map_role_arn(account)`.
  2. On failure, set `coverage.accounts[account] = "no_map_role"`. If this is the connection's own account, also set `map_access = 'lost'`.
  3. Call `ec2.describe_regions` for the enabled set.
  4. Run `network`, `compute` and `data` per Region, four Regions at a time (`ThreadPoolExecutor(max_workers=4)` inside `run_in_threadpool`), then `account.collect` once.
- **Merging:**
  - Tags from tagging are merged into nodes by ARN; tags a collector already read take priority.
  - `cfn_stack` comes from `stack_of[native_id]`.
- **Status:**
  - `failed` if no account could be assumed;
  - `partial` if any call is `denied`, `throttled` or `error`, or if any account is `no_map_role`;
  - otherwise `succeeded`.
- **Snapshot writes:**
  1. Insert `status='running'` first.
  2. Insert nodes in batches of 500.
  3. Update `status`, `finished_at`, `regions`, `node_count`, and `coverage = {"accounts": {...}, "calls": {action: {region: Coverage}}, "uncovered": {...}}`.
- **Retention:** then delete snapshots beyond the newest 3 for the connection.
- **Jobs:**
  - `costmap.discover(tenant_id, connection_id)`: queue `"costmap"`, `retry=1`.
  - `costmap.poll(timestamp)`: periodic cron `"23 3 * * *"`, `queueing_lock="costmap.poll"`. It uses `scheduler_scope`, selects `provider='aws' AND status = ANY(usable) AND map_access='on'`, and defers each connection.

- [ ] **Step 1: Write the failing tests.** Use a fake `SessionFactory`, as `test_inventory.py` does, returning a session whose `client(service, region)` gives `Stubber`-backed clients from Tasks 4–6 fixtures.
  - `test_discovery_writes_snapshot_and_nodes` (the count, `collector_version == "s1.0"`, RLS scope);
  - `test_skips_when_map_not_on`;
  - `test_skips_non_aws_connections`;
  - `test_empty_region_succeeds` (Review Focus 5);
  - `test_discovery_marks_map_lost_when_role_disappears` (Review Focus 1: assume AccessDenied gives status `failed`, `map_access == 'lost'`, and the connection health is unchanged);
  - `test_member_account_without_role_is_partial`;
  - `test_regions_limited_to_costed_plus_us_east_1`;
  - `test_tags_merged_by_arn_and_stack_set`;
  - `test_retention_keeps_three`;
  - `test_poll_defers_only_map_on_connections`;
  - `test_tasks_registered` (`costmap.discover` and `costmap.poll` appear in the job app; extend `tests/test_worker_jobs.py` if it asserts the task list).
- [ ] **Step 2: Run** `uv run pytest tests/test_costmap_discovery.py tests/test_worker_jobs.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `discovery.py` and `jobs.py`, and register the blueprint.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(costmap): daily discovery into immutable snapshots`.

---

### Task 8: API routes

**Files:**
- Create: `costmap/routes.py`
- Modify: `main.py` (include the router); the route-table and membership tests (`tests/test_route_membership.py` and any route-table test that lists every route)
- Test: `apps/api/tests/test_costmap_routes.py`

**Interfaces:**
- `POST /v1/tenants/{tenant_id}/connections/{connection_id}/map/enable`: **admin**.
  - 404 for a non-AWS connection, or one that is not this tenant's.
  - Returns `{"updateUrl": stack_update_url(<2.1.0 template URL>, conn.stack_name), "parameter": "EnableApplicationMap", "value": "true"}`.
  - Audits `connection.map_requested`.
  - It does not change `map_access`; the callback does.
- `POST /v1/tenants/{tenant_id}/map/refresh`: **member or admin**. Calls `defer_discover` for each AWS connection with `map_access='on'`, and returns `{"queued": n}`.
- `GET /v1/tenants/{tenant_id}/map/coverage`: **viewer and up**. Returns, per AWS connection:
  - `{connectionId, mapAccess, mapCheckedAt, latest: null | {snapshotId, status, startedAt, finishedAt, regions, nodeCount, countsByKind: {kind: n}, couldntSee: [{"item": str, "detail": str}]}}`.
  - `couldntSee` is built from `coverage` with the ADR §11 wording:
    - denied calls (grouped by service);
    - `no_map_role` accounts;
    - `uncovered` counts ("3 Step Functions state machines we don't draw yet");
    - the fixed lines for Lambda placement, CloudFront origins and API Gateway integrations ("Not read, because these settings can hold secrets"), SNS subscribers (not offered), and actual traffic (needs VPC Flow Logs).
- All routes use `require_role`, and none is reachable with a connect-invite session.

- [ ] **Step 1: Write the failing tests:**
  - `test_enable_returns_update_url_for_admin`;
  - `test_enable_forbidden_for_member`;
  - `test_enable_404_for_gcp_connection`;
  - `test_refresh_defers_for_map_on_connections`;
  - `test_coverage_lists_couldnt_see_lines`;
  - `test_coverage_viewer_allowed`;
  - `test_routes_not_reachable_with_invite_session`.
- [ ] **Step 2: Run** `uv run pytest tests/test_costmap_routes.py tests/test_route_membership.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the routes and register them.
- [ ] **Step 4: Run** the same command, then the full API suite with `uv run pytest -q`. Expected: PASS, except the two known pre-existing `test_ingestion_pipeline` failures.
- [ ] **Step 5: Commit** `feat(costmap): enable, refresh and coverage routes`.

---

### Task 9: The Applications screen (opt-in and discovery status), and the map toggle on Connect AWS

**Files:**
- Create: `apps/web/src/pages/Applications.tsx`, `apps/web/src/api/costmap.ts`, `apps/web/src/pages/Applications.test.tsx`
- Modify:
  - `apps/web/src/app/router.tsx` (route `/applications`);
  - the nav component (the "Applications" item becomes active rather than "later");
  - `apps/web/src/api/types.ts` (`mapAccess` on the connection);
  - `apps/web/src/api/demo.ts` (demo data: one AWS connection with `map_access='on'` and a sample coverage);
  - the AWS connect step `ConnectNew` (an "Application map (optional)" checkbox, off by default, passed as `enableMap` to the intent and quick-create request; extend the API intent body with `enableMap: bool = False`, and use it in `access_quick_create_url`).

**Behaviour** (matches the published journey design, screens 20 and 4; uses the app's current tokens and components):
- **`map_access` `off`:** explain what the role reads and never reads (lists from ADR §2, in plain words), with the button "Update AWS setup" (admin only). The button calls `enable` and opens `updateUrl` in a new tab, followed by the three numbered steps: open the stack, set EnableApplicationMap to true, tick the IAM box.
- **`requested`:** "Waiting for AWS: update the stack, then we check the role." Shows the last check time.
- **`lost`:** a warning, plus the same button.
- **`on`:**
  - the last discovery (time, Regions, resources found, by kind);
  - the "What we couldn't see" list;
  - "Refresh" (member and up);
  - an empty-state line saying that drawing applications arrives in the next stage.
- **Viewers** see the status but no action buttons.

- [ ] **Step 1: Write the failing Vitest tests:**
  - `renders opt-in with Update AWS setup for admins`;
  - `hides actions for viewers`;
  - `shows discovery summary and couldn't-see list when on`;
  - `refresh calls the API`;
  - `connect AWS sends enableMap only when ticked`.
- [ ] **Step 2: Run** `pnpm --filter web test -- Applications`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `pnpm --filter web test && pnpm --filter web lint && pnpm --filter web typecheck && pnpm --filter web build` (the size budget must pass). Expected: PASS.
- [ ] **Step 5: Commit** `feat(web): Applications opt-in and discovery status`.

---

## After the tasks

- **ADR-023.** Set the status to **Accepted (15 Dec 2026)**. Record:
  - Q2 = no (calls stay excluded);
  - Q1 = keep the resource role as it is for now;
  - the amendments: `cloud_connection.map_access`/`map_checked_at` instead of `capabilities.map`, raw node kinds for stage 2, and `node_count` on `map_snapshot`.
- **Real-account tests T1, T2 and T8** (owner action, on the staging AWS account): update the stack to 2.1.0 with `EnableApplicationMap=true`, then confirm that Check access, one discovery and the coverage are right.
- **Explainer page.** Add a change-log entry: "AWS first; other clouds incoming; application map stage 1".
