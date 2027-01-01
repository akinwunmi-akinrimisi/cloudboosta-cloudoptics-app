"""Process settings, read from environment variables prefixed ``CLOUDOPTICS_``."""

import ipaddress
import logging
import re
import uuid
from datetime import date
from functools import lru_cache
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from cloudoptics.platform.logs import OwnWords

log = logging.getLogger(__name__)

DEV_AUTH_SECRET = "dev-only-secret-change-me-0123456789abcdef"  # noqa: S105 - refused outside dev
DEV_DATA_KEY = "Y2xvdWRvcHRpY3MtbG9jYWwtZGV2LWtleS0zMmJ5dGU="  # dev only gitleaks:allow

# Local placeholders for the AWS connection settings. The template host is under the reserved
# ".invalid" TLD, so nobody can register it and serve a template to a customer who copies it.
PLACEHOLDER_PRINCIPAL_ARN = "arn:aws:iam::000000000000:role/CloudopticsBroker"
PLACEHOLDER_TEMPLATE_BASE = "https://cloudoptics-templates.invalid/cfn/v1"
# Templates are served only from the bucket infra/aws/bootstrap.py creates:
# cloudoptics-public-<12-digit account ID>, virtual-hosted-style S3 URL over HTTPS.
_TEMPLATE_HOST = re.compile(r"cloudoptics-public-\d{12}\.s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com")
_PRINCIPAL_ARN = re.compile(r"arn:aws:iam::(\d{12}):role/[\w+=,.@/-]+")
# The broker role each deployed environment's customers trust (infra/aws/bootstrap.py NAMES; a
# test keeps the two equal). A stack made from production's link must trust production's
# broker only, and staging's only staging's (ADR-036): each also lives in its own AWS account.
BROKER_ROLE_NAMES = {"staging": "CloudopticsBroker", "production": "CloudopticsProductionBroker"}


# The addresses each payment provider sends webhooks from, as published (read 25 Dec 2026):
# docs.stripe.com/ips "Webhook notifications" (machine list stripe.com/files/ips/ips_webhooks.txt;
# Stripe gives seven days' notice of a change on its api-announce list), and Paystack's
# "IP whitelisting" (docs-v2.paystack.com/docs/payments/webhooks/).
STRIPE_WEBHOOK_IPS = (
    "3.18.12.63,3.130.192.231,13.235.14.237,13.235.122.149,18.211.135.69,35.154.171.200,"
    "52.15.183.38,54.88.130.119,54.88.130.237,54.187.174.169,54.187.205.235,54.187.216.72,"
    "35.157.207.129,3.69.109.8,3.120.168.93"
)
PAYSTACK_WEBHOOK_IPS = "52.31.139.75,52.49.173.169,52.214.14.220"


class StartupRefusedError(OwnWords, RuntimeError):
    """The API or the worker refuses to start: a setting is refused (``get_settings``), or the
    AWS connection settings are not ours (staging and production). Its message is setting
    names, the environment, our broker role's name and our validators' words (or pydantic's,
    which never quote the input), never a setting's value; a refused billing catalogue names
    the price's position and the field (``billing/catalogue.py``): logged with its type, so a
    deploy that fails its health check says what to fix (docs/11g RB-18)."""


def _addresses(value: str) -> frozenset[str]:
    """Comma-separated IP addresses (blanks ignored), normalised; ValueError on anything else."""
    return frozenset(str(ipaddress.ip_address(v.strip())) for v in value.split(",") if v.strip())


def _workspace_ids(value: str) -> tuple[uuid.UUID, ...]:
    """Comma-separated workspace ids (blanks ignored), sorted; ValueError on anything else."""
    return tuple(sorted({uuid.UUID(v.strip()) for v in value.split(",") if v.strip()}))


class Settings(BaseSettings):
    # A refused value is never quoted in the error (it may be a secret: ADR-032 section 7).
    model_config = SettingsConfigDict(
        env_prefix="CLOUDOPTICS_", extra="ignore", hide_input_in_errors=True
    )

    environment: Literal["local", "test", "demo", "staging", "production"] = "local"
    # The commit the image was built from (container.yml passes it to apps/api/Dockerfile).
    # /healthz shows it, so Deploy production can check which release staging runs (ADR-036).
    build_sha: str = ""
    log_level: str = "INFO"
    service_name: str = "cloudoptics-api"
    cors_origins: list[str] = ["http://localhost:5173"]

    # Migrations run as the schema owner; the app connects as a role without BYPASSRLS.
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/cloudoptics"
    app_database_url: str = "postgresql+psycopg://cloudoptics_app:app@localhost:5432/cloudoptics"
    # PostgreSQL's JIT compiler for the app's connections. Off: the requests' statements run in
    # milliseconds to a few hundred, and compiling them took longer than it saved (30 ms for a
    # three-block lookup, 200 ms of a 270 ms statement; ADR-028 §6.3). PostgreSQL docs: "For
    # short queries the added overhead of performing JIT compilation will often be higher than
    # the time it can save."
    db_jit: bool = False

    # Database connections (ADR-029). The staging database (DigitalOcean, 1 GiB) takes 22
    # connections from clients; the API (twice while a deploy replaces it), the worker, the
    # migrate job and one admin session share them, and tests/test_connection_budget.py adds
    # them up from these defaults and infra/digitalocean/app.yaml. These defaults are the API's.
    # Requests: each holds one connection for its transaction. 3 at once is what the database's
    # one vCPU serves (PostgreSQL wiki: cores x 2 + disks); more requests wait here, at most
    # db_pool_timeout seconds, then get a 503 with Retry-After instead of a database refusal.
    db_pool_size: int = Field(default=3, ge=1, le=50)  # SQLAlchemy reads 0 as "no limit"
    db_max_overflow: int = Field(default=0, ge=0, le=50)  # and -1 as "no overflow limit"
    db_pool_timeout: float = Field(default=5.0, gt=0, le=120)
    # Short writes made while a request holds its connection (rate-limit counters, the support
    # access log, platform/db.py get_side_engine). Rate limits let a request through after 2 s.
    # API only: no worker job reaches it (a test walks the jobs' calls), so the worker's
    # budget counts none.
    db_side_pool_size: int = Field(default=1, ge=1, le=10)
    db_side_max_overflow: int = Field(default=0, ge=0, le=10)
    db_side_pool_timeout: float = Field(default=2.0, gt=0, le=30)
    # The job queue's pool where jobs are only queued (the API, scripts): one statement each.
    # 0 kept open means start-up does not wait for the database and an idle API holds none
    # (psycopg_pool closes a connection unused for 10 minutes). The worker sizes its own pool
    # from worker_concurrency (platform/jobs.py worker_pool_kwargs).
    jobs_pool_min_size: int = Field(default=0, ge=0, le=10)
    jobs_pool_max_size: int = Field(default=1, ge=1, le=10)
    jobs_pool_timeout: float = Field(default=5.0, gt=0, le=120)
    # /readyz gives up on the database after this long and answers 503: below App Platform's
    # health-check timeout_seconds (app.yaml), so the check gets an answer, not a hang.
    readyz_timeout_s: float = Field(default=1.5, gt=0, le=10)

    # "oidc" in staging/production (WorkOS AuthKit or Keycloak, ADR-006); "dev" signs local
    # tokens with a shared secret and is refused in production.
    auth_mode: Literal["oidc", "dev"] = "dev"
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_url: str = ""
    # WorkOS AuthKit (ADR-006). With a client ID, the JWKS URL and issuers are derived; the API
    # key lets the API read a user's email when the access token does not carry it.
    workos_client_id: str = ""
    workos_api_key: str = ""
    workos_api_base: str = "https://api.workos.com"
    dev_auth_secret: str = DEV_AUTH_SECRET

    # Base64 32-byte key for the local encryptor (connectors/crypto.py): local, test and demo
    # encrypt with it. With a KMS key it only reads ciphertexts written before KMS, until the
    # re-encryption job has rewritten them all; then staging and production may drop it.
    local_data_key: str = DEV_DATA_KEY
    # AWS KMS envelope encryption (ADR-007): a symmetric key in Cloudoptics' broker account,
    # used through the broker credentials. Set: new secrets are encrypted under KMS data keys.
    kms_key_id: str = ""
    kms_region: str = "eu-west-2"
    # Staging setup turns this on once the re-encryption has run. The API and worker then
    # refuse to start without a KMS key, and the development data key is no longer refused
    # (it is ignored: with KMS required, old ciphertexts need the real local key or none).
    kms_required: bool = False
    data_key_cache_seconds: int = Field(default=300, ge=0, le=3600)
    data_key_cache_entries: int = Field(default=1024, ge=1, le=100_000)
    data_key_max_uses: int = Field(default=1000, ge=1)

    # Where the broker's own AWS credentials come from (ADR-007). "roles_anywhere": IAM Roles
    # Anywhere with the X.509 certificate and key below (short-lived, refreshed before
    # expiry). "default_chain": boto3's default chain, i.e. the IAM user key on App Platform;
    # the explicit fallback. "auto": Roles Anywhere once a certificate is set, else the chain.
    broker_credentials: Literal["auto", "roles_anywhere", "default_chain"] = "auto"
    # PEM (or base64 of PEM): the end-entity certificate first, then any intermediates.
    roles_anywhere_certificate: str = ""
    roles_anywhere_private_key: SecretStr = SecretStr("")
    roles_anywhere_trust_anchor_arn: str = ""
    roles_anywhere_profile_arn: str = ""
    roles_anywhere_role_arn: str = ""
    roles_anywhere_session_seconds: int = Field(default=3600, ge=900, le=3600)

    # Azure (ADR-020): the multi-tenant Entra app customers consent to, and its certificate
    # credential (no client secret). The certificate and key are rotated by Staging setup
    # (infra/azure/entra_certificate.py); PEM or base64 of PEM, like Roles Anywhere's.
    azure_client_id: str = ""
    azure_certificate: str = ""
    azure_private_key: SecretStr = SecretStr("")
    azure_authority_url: str = "https://login.microsoftonline.com"
    azure_arm_url: str = "https://management.azure.com"
    # Blob endpoints are https://<account>.<suffix>; tests point this at the fake.
    azure_blob_suffix: str = "blob.core.windows.net"
    azure_blob_scheme: Literal["https", "http"] = "https"
    # "Connect Azure" (sign in with Microsoft, ADR-020): reuses the client ID and certificate
    # above. Where Microsoft sends the browser back; empty: ``app_url`` + the callback page.
    # It must be a Web redirect URI on the app registration, exactly.
    azure_signin_redirect_url: str = ""
    # Microsoft's sign-in page; empty: ``azure_authority_url`` + /organizations/... (the E2E
    # stack points it at its stand-in page).
    azure_signin_authorize_url: str = ""
    # The Azure region for the storage account the sign-in creates.
    azure_signin_location: str = "westeurope"
    # The "Deploy to Azure" template (infra/azure/cloudoptics-access.json), served raw from
    # the public repository, which Microsoft documents for the button.
    azure_template_url: str = (
        "https://raw.githubusercontent.com/akinwunmi-akinrimisi/cloudboosta-cloudoptics-app/"
        "main/infra/azure/cloudoptics-access.json"
    )

    # DigitalOcean sign-in (ADR-021, "Connect DigitalOcean"): the OAuth application registered
    # in DigitalOcean's control panel (API -> OAuth Applications). Without both, onboarding
    # offers only the token paste. The scope is space-separated and configurable because
    # DigitalOcean does not document whether OAuth grants granular scopes: the per-scope access
    # checks then say exactly what is missing. ``read`` is the documented fallback.
    do_oauth_client_id: str = ""
    do_oauth_client_secret: SecretStr = SecretStr("")
    do_oauth_scope: str = (
        "account:read billing:read droplet:read block_storage:read snapshot:read "
        "reserved_ip:read load_balancer:read database:read monitoring:read tag:read"
    )
    # Where DigitalOcean sends the browser back; empty: ``app_url`` + the callback page. It must
    # match the application's registered callback URL exactly.
    do_oauth_redirect_url: str = ""
    do_oauth_authorize_url: str = "https://cloud.digitalocean.com/v1/oauth/authorize"
    # Token and revoke endpoints (``/v1/oauth/token``, ``/v1/oauth/revoke``) are under this.
    do_oauth_base_url: str = "https://cloud.digitalocean.com"
    # PKCE (S256): required for public clients, allowed for confidential ones.
    do_oauth_pkce: bool = True
    # Tokens last 30 days; renew this many days before expiry (the hourly job).
    do_oauth_refresh_days: int = Field(default=7, ge=1, le=29)

    # Jira issues from a recommendation (PRD v2 4b, ADR-033). Off by default, like every
    # feature that needs an owner account (24 Dec 2026): every Jira route answers 404 and no
    # job calls Atlassian until it is on. Env CLOUDOPTICS_JIRA_ISSUES. The OAuth 2.0 (3LO) app
    # is registered in Atlassian's developer console by the owner; without its client ID and
    # secret, "Connect Jira" says it is not set up.
    jira_issues: bool = False
    jira_client_id: str = ""
    jira_client_secret: SecretStr = SecretStr("")
    # Where Atlassian sends the browser back; empty: ``app_url`` + the callback page. It must
    # be the app's callback URL in the developer console, exactly.
    jira_redirect_url: str = ""

    # AWS connection (PRD FR-CON-01/13). Templates must be served from S3 for quick-create.
    # The defaults are local placeholders; the API and worker refuse them in staging and
    # production (require_aws_connection_settings).
    cloudoptics_principal_arn: str = PLACEHOLDER_PRINCIPAL_ARN
    cfn_billing_template_url: str = f"{PLACEHOLDER_TEMPLATE_BASE}/billing-role.yaml"
    cfn_resource_template_url: str = f"{PLACEHOLDER_TEMPLATE_BASE}/resource-role.yaml"
    aws_region: str = "eu-west-2"
    # Cloudoptics' broker role (the principal in customers' trust policies). When set, the
    # process credentials assume it first and it assumes the customer role (role chaining).
    aws_broker_role_arn: str = ""
    # Quick-create needs the templates in our S3 bucket. Until that bucket exists, onboarding
    # offers the template as a download for a manual "Upload a template file" in AWS.
    cfn_quick_create_enabled: bool = False
    cfn_template_download_base: str = (
        "https://raw.githubusercontent.com/akinwunmi-akinrimisi/cloudboosta-cloudoptics-app/"
        "main/infra/cloudformation"
    )

    # "inline" runs background jobs inside the request (local, tests, demo); staging and
    # production use the Procrastinate queue and a worker process.
    jobs_mode: Literal["inline", "queue"] = "inline"
    # Jobs one worker process runs at once. Each extra slot can hold one more bill load in
    # memory, so this is sized to the worker's memory: 2 for the 512 MB staging worker. Raise it
    # (CLOUDOPTICS_WORKER_CONCURRENCY) only with a larger worker instance.
    worker_concurrency: int = Field(default=2, ge=1, le=32)

    # Days between a workspace deletion request and the deletion, while admins can cancel it
    # (docs/08 §1.7). PRD US-8.3: the data is gone within 30 days of the request.
    tenant_deletion_grace_days: int = Field(default=7, ge=1, le=21)

    # Billing ingestion. With a folder set, normalised FOCUS Parquet is written there per
    # tenant and version (local development); staging keeps aggregates in PostgreSQL only
    # until object storage is provisioned (docs/11b §2.3).
    normalised_dir: str = ""
    # Limits on what one export may make the shared worker read (the customer writes the
    # bucket). A version past one is recorded as failed with the limit it hit.
    cur_max_manifest_bytes: int = 8 * 1024 * 1024
    cur_max_data_files: int = 500
    cur_max_period_bytes: int = 8 * 1024**3
    cur_max_period_rows: int = 20_000_000
    # The poll's automatic reload of the months loaded under an older bill mapping (MAP-RELOAD,
    # ADR-035): off until the owner turns it on, because it rewrites stored bill rows. Off, the
    # poll queues none and a queued one reloads nothing; an admin's Reload bills works either
    # way. Env CLOUDOPTICS_MAPPING_RELOAD_ENABLED.
    mapping_reload_enabled: bool = False
    # Bill-only accounts (in the bills, not seen in the Organization) scanned per connection.
    max_bill_only_accounts: int = 100

    # Cloudoptics staff who may set exchange rates (comma-separated emails). A platform-admin
    # role with MFA replaces this list with the admin console (WBS ADM-10).
    platform_admin_emails: str = ""
    # Reference exchange-rate feed (ADR-010): a JSON URL answering {"base": "USD",
    # "rates": {"NGN": 1530.2, ...}}, as open.er-api.com does. Empty: no feed.
    fx_feed_url: str = ""
    # The stale-rate alert (ADR-010, PRD FR-FX-07): each working day at 08:15 Lagos time, one
    # email to the rate owner listing every currency whose latest manual rate is more than 3
    # working days old (``fx.stale``). Off by default: staging has a live mail provider and
    # staff addresses, so switching it on is the owner's decision. Off, the job sends nothing
    # and writes nothing. infra/digitalocean does not set it (test_fx_stale.py ties the two).
    # Env CLOUDOPTICS_FX_STALE_ALERTS.
    fx_stale_alerts: bool = False
    # Who gets that alert (comma-separated emails, never logged); empty: every
    # ``platform_admin_emails`` address. Env CLOUDOPTICS_FX_RATE_OWNER_EMAILS.
    fx_rate_owner_emails: str = ""
    # Our own AWS access failing (OURSIDE-ALERT, docs/11g RB-34, ADR-029 §8): every 15 minutes
    # the worker checks our own AWS credentials (``connectors.ourside``); once they have been
    # refused for 10 minutes, or four sweeps in a row have failed (refused or no answer), it
    # emails staff once, and once more when they work again; with Roles Anywhere it also warns
    # 7 days and 1 day before the certificate expires. It goes to every ``platform_admin_emails``
    # address.
    # Off, the job and the checks read, call, send and write nothing. Unset, it is on in
    # staging and production (``_ourside_alerts_where_deployed``), unlike the stale-rate alert:
    # it tells staff about our own fault and no customer sees it; and off in development and CI,
    # whose AWS credentials are a developer's or none. Env CLOUDOPTICS_OURSIDE_ALERTS (no GitHub
    # variable: the environment turns it on).
    ourside_alerts: bool = False

    # GetMetricData metric queries each tenant may spend per day (WBS CC-13). AWS bills
    # $0.01 per 1,000 metrics, so 20,000 is about $0.20 a day in the customer's account.
    metrics_daily_budget: int = 20_000

    # The cost map's AWS split cost allocation data opt-in (founder Q5, ADR-023). Off until owner
    # test T11 proves template 2.2.0's export switch on a real account; when off, the guided
    # steps and the on-demand export check are hidden. Env CLOUDOPTICS_COSTMAP_SPLIT_OFFER.
    costmap_split_offer: bool = False
    # The newest cloudoptics-access template version customers can get: the one hosted at
    # cfn_access_template_url and served under /cfn (infra/cloudformation/published). The app
    # never shows or offers a newer version than this, so a template merged before the owner
    # publishes it (infra/cloudformation/published/README.md, steps 2 and 3) stays invisible.
    # Env CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED. The default matches infra/digitalocean/app.yaml
    # (test_access_template_published): 2.3.0 since the founder approved O1 on 24 Dec 2026.
    access_template_published: str = "2.3.0"
    # The budget guardrail check (PRD v2 GRD, ADR-026): reads whether each AWS connection has a
    # budget alert or a budget action, on connect and daily, and shows a missing one first on the
    # Overview. Off by default, as every new feature (ADR-026): it is turned on after access
    # template 2.4.0 is published (infra/cloudformation/published/README.md), through
    # infra/digitalocean/app.yaml and Staging setup, so the Overview's "update access" offer works
    # from day one. Env CLOUDOPTICS_GUARDRAIL_CHECK.
    guardrail_check: bool = False
    # The data-location map and the region planner (PRD v2 stage 6a, LOC; ADR-035): built now and
    # off until design partners confirm the need (LOC AC1, founder 24 Dec 2026). Off, both routes
    # answer 404 like a route that does not exist, the page and its link are hidden, and the
    # planner's price job fetches nothing. infra/digitalocean/app.yaml does not set it, so every
    # deployment runs this default (test_location.py ties the two). Env
    # CLOUDOPTICS_DATA_LOCATION.
    data_location: bool = False
    # The founder weekly review (PRD v2 REV, ADR-038): replaces the weekly digest. Off, the
    # digest goes out exactly as before, the review's routes answer 404 and the app shows no
    # link to it. On, each Monday sends the review instead of the digest, never both.
    # infra/digitalocean/app.yaml does not set it (test_review.py ties the two). Env
    # CLOUDOPTICS_WEEKLY_REVIEW.
    weekly_review: bool = False
    # The early spike warning (PRD v2 4b-ALR, ADR-039): hourly usage metrics read through the
    # accepted CloudWatch limit, an email when an hour's estimate is well above usual. Off, the
    # job reads nothing and the routes answer 404; on, each workspace still turns it on in its
    # settings (off by default) and, with billing on, needs the Growth plan. Carried by
    # Staging/Production setup from the GitHub variables SPIKE_WARNING and
    # PRODUCTION_SPIKE_WARNING; infra/digitalocean/app.yaml does not set it (test_spike_warning.py
    # ties the two). Env CLOUDOPTICS_SPIKE_WARNING.
    spike_warning: bool = False
    # The application diagram's AWS Architecture Icons (ADR-023 section 7, Q6). On during the
    # beta (founder S4-F3, 16 Dec 2026); false swaps every AWS icon for a neutral glyph on screen
    # and in every export, if counsel says no. Env CLOUDOPTICS_COSTMAP_AWS_ICONS.
    costmap_aws_icons: bool = True
    # The stage 5a exit gate (GET /v1/admin/analytics/map-gate) counts every workspace except
    # these: Cloudoptics' own and test workspaces (founder S4-F2, 16 Dec 2026). Comma-separated
    # workspace ids, kept by staff. Env CLOUDOPTICS_MAP_GATE_EXCLUDED_WORKSPACES.
    map_gate_excluded_workspaces: str = ""
    # Cost map stage S5b, deployment advice (ADR-024): off everywhere until the owner turns it on
    # (owner action O9) for the listed workspaces only (comma-separated workspace ids; empty
    # means none). Elsewhere every S5b job is a no-op. Env CLOUDOPTICS_COSTMAP_DEPLOY and
    # CLOUDOPTICS_COSTMAP_DEPLOY_WORKSPACES.
    costmap_deploy: bool = False
    costmap_deploy_workspaces: str = ""
    # Cost map stage 5b, the architecture moves M1-M12 (ADR-023 §6; 5b-MOVES): advice only, no
    # AWS call. Off everywhere until the owner turns it on for the listed workspaces only
    # (comma-separated workspace ids; empty means none); elsewhere its route answers 404 and its
    # price job does nothing. Env CLOUDOPTICS_COSTMAP_MOVES and
    # CLOUDOPTICS_COSTMAP_MOVES_WORKSPACES.
    costmap_moves: bool = False
    costmap_moves_workspaces: str = ""
    # The monthly acceptance judges (a), (b) and (c) (ADR-024 §8, plan Task 38): on for staging
    # and design partners only. Off, ``costmap.judge`` writes nothing and calls nothing; it also
    # needs deployment advice on for the workspace. Env CLOUDOPTICS_COSTMAP_DEPLOY_JUDGES.
    costmap_deploy_judges: bool = False
    # Cloudboosta reviews each recommended re-platform option before the customer sees its
    # numbers (S47, X5; plan Tasks 25 and 27). The report job marks them ``review_needed`` while
    # this is on. Env CLOUDOPTICS_COSTMAP_DEPLOY_REVIEW.
    costmap_deploy_review: bool = True
    # "Ask Cloudboosta to build this" (plan Task 28, FQ3 = a): each new request emails every
    # ``platform_admin_emails`` address a link to it and nothing else (S48). Off, requests are
    # recorded and listed for staff only. Env CLOUDOPTICS_COSTMAP_BUILD_REQUEST_EMAIL.
    costmap_build_request_email: bool = True
    # The report's wording by Claude (plan Task 26, Q7 = A, X2): off until the owner turns it on
    # (O11). Off, or without a key, every section is template text and nothing is sent. The
    # model writes from the customer evidence pack only (labels, never real names); its text is
    # shown only after it passes the validator. Env CLOUDOPTICS_NARRATIVE_ENABLED,
    # CLOUDOPTICS_NARRATIVE_MODEL, CLOUDOPTICS_ANTHROPIC_API_KEY (never logged) and
    # CLOUDOPTICS_NARRATIVE_TIMEOUT_S.
    narrative_enabled: bool = False
    narrative_model: str = "claude-opus-5-5"
    anthropic_api_key: SecretStr | None = None
    narrative_timeout_s: float = 60.0

    # The workspace that owns the staging connection judge (a2) runs its round trips under
    # (PR 12b-2 writes map_judge_run rows there). Its verdicts cap the translations' confidence
    # in every workspace's report (#177 review I1). Unset: no verdict is read and the caps stay
    # at medium. One workspace id. Env CLOUDOPTICS_COSTMAP_ROUNDTRIP_WORKSPACE.
    costmap_roundtrip_workspace: str = ""

    # Email through Postmark (docs/11a). Without a server token, emails are logged and not
    # sent. The sender's address or domain must be verified in Postmark.
    postmark_server_token: str = ""
    email_from: str = "CloudOptics <alerts@cloudboosta.com>"
    # Public address of the web app, for links in emails.
    app_url: str = "http://localhost:5173"
    # Public address of this API, for the stack's callback. Empty: ``app_url`` + ``/api``
    # (App Platform routes /api to the API).
    api_public_url: str = ""

    # Rate limits (WBS API-8, docs/09 §3.1), per minute, shared by every API instance through
    # PostgreSQL. Users and workspaces on authenticated routes; client addresses on the public
    # routes (the stack callback, the dev token, the sign-in config).
    rate_limit_enabled: bool = True
    rate_limit_user_per_minute: int = 300
    rate_limit_tenant_per_minute: int = 1_000
    rate_limit_public_per_minute: int = 60
    rate_limit_callback_per_minute: int = 20
    # The public site's first-party beacon (SITE-15): page views and clicks per visitor address.
    rate_limit_site_per_minute: int = 120
    # "Send to my cloud admin" emails a workspace may send in 24 hours (ADR-022).
    connect_invites_per_day: int = 10
    # The request header that carries the client's address. App Platform sets
    # "do-connecting-ip" (its X-Forwarded-For names DigitalOcean's ingress, and clients can
    # send their own), so staging and production use that unless set; elsewhere the socket
    # peer is used. No other forwarding header is ever trusted.
    client_ip_header: str | None = None

    # In-process cache of the costliest aggregate responses, keyed by tenant and data version.
    query_cache_entries: int = 512
    query_cache_ttl_seconds: int = 600

    # Plans and billing (PRD v2 4a, ADR-032). Off until the owner turns it on; built against
    # Stripe's and Paystack's test modes only (founder rule, 24 Dec 2026): live keys are refused.
    # Off, every billing route answers 404 and nothing calls either provider. Prices and spend
    # bands come from CLOUDOPTICS_BILLING_CATALOGUE_JSON (else the marked placeholder file,
    # which staging and production refuse with billing on). The API keys and the webhook
    # secrets are separate settings, never logged and never returned:
    # CLOUDOPTICS_BILLING_STRIPE_SECRET_KEY (sk_test_/rk_test_),
    # CLOUDOPTICS_BILLING_STRIPE_WEBHOOK_SECRET (whsec_),
    # CLOUDOPTICS_BILLING_PAYSTACK_SECRET_KEY (sk_test_),
    # CLOUDOPTICS_BILLING_PAYSTACK_WEBHOOK_SECRET (whsec_, optional: Paystack's webhook signing
    # secret; without it webhooks are checked with the secret key, the x-paystack-signature
    # Paystack sends while the integration has one; with it, only Paystack-Signature. ADR-032
    # section 5, review round 6).
    billing_enabled: bool = False
    billing_catalogue_json: str = ""
    billing_stripe_secret_key: SecretStr = SecretStr("")
    billing_stripe_webhook_secret: SecretStr = SecretStr("")
    billing_paystack_secret_key: SecretStr = SecretStr("")
    billing_paystack_webhook_secret: SecretStr = SecretStr("")
    # Accept webhooks only from the addresses each provider publishes (read through
    # ``trusted_ip_header``). Turn off for a local tunnel such as ``stripe listen``.
    billing_webhook_check_ip: bool = True
    # Those addresses, comma-separated (by default the published lists above): when a provider
    # announces a new one, set it here, with no release. A webhook from any other address is
    # refused (403) and logged with the address, so a missed change shows in the logs.
    billing_stripe_webhook_ips: str = STRIPE_WEBHOOK_IPS
    billing_paystack_webhook_ips: str = PAYSTACK_WEBHOOK_IPS
    # How many days an unpaid plan is kept, from when the provider says the payment failed
    # (founder decision D5, 1 to 60; Stripe's own retries end sooner or later than this).
    billing_past_due_grace_days: int = 14
    # Design partners (PRD section 7: free during beta, then a launch price): comma-separated
    # workspace ids, and the last day of their free use, a date (YYYY-MM-DD) in UTC: free
    # through 23:59:59 UTC that day, as the app reads today in UTC (empty: no end date,
    # founder decision D3).
    billing_design_partners: str = ""
    billing_design_partner_until: str = ""

    @property
    def trusted_ip_header(self) -> str:
        if self.client_ip_header is not None:
            return self.client_ip_header.strip().lower()
        return "do-connecting-ip" if self.environment in ("staging", "production") else ""

    @property
    def public_api_url(self) -> str:
        return (self.api_public_url or f"{self.app_url}/api").rstrip("/")

    @property
    def do_oauth_enabled(self) -> bool:
        return bool(self.do_oauth_client_id and self.do_oauth_client_secret.get_secret_value())

    @property
    def do_oauth_callback_url(self) -> str:
        return (
            self.do_oauth_redirect_url
            or f"{self.app_url.rstrip('/')}/connect/digitalocean/callback"
        )

    @property
    def jira_configured(self) -> bool:
        return bool(self.jira_client_id and self.jira_client_secret.get_secret_value())

    @property
    def jira_callback_url(self) -> str:
        return self.jira_redirect_url or f"{self.app_url.rstrip('/')}/settings/jira/callback"

    @property
    def azure_signin_callback_url(self) -> str:
        return (
            self.azure_signin_redirect_url or f"{self.app_url.rstrip('/')}/connect/azure/callback"
        )

    @property
    def cfn_access_template_url(self) -> str:
        """The single stack, hosted next to the billing template (infra/aws/bootstrap.py)."""
        return self.cfn_billing_template_url.rsplit("/", 1)[0] + "/cloudoptics-access.yaml"

    @property
    def oidc_configured(self) -> bool:
        return bool(self.workos_client_id or self.oidc_jwks_url)

    @property
    def platform_admins(self) -> frozenset[str]:
        return frozenset(
            e.strip().lower() for e in self.platform_admin_emails.split(",") if e.strip()
        )

    @property
    def fx_rate_owners(self) -> frozenset[str]:
        """Who the stale-rate alert goes to: the rate owners, else every staff address."""
        owners = frozenset(
            e.strip().lower() for e in self.fx_rate_owner_emails.split(",") if e.strip()
        )
        return owners or self.platform_admins

    @property
    def map_gate_excluded(self) -> tuple[uuid.UUID, ...]:
        return _workspace_ids(self.map_gate_excluded_workspaces)

    @field_validator("access_template_published")
    @classmethod
    def _template_version(cls, value: str) -> str:
        if not re.fullmatch(r"\d+\.\d+\.\d+", value.strip()):
            raise ValueError("access_template_published must be a version such as 2.2.0")
        return value.strip()

    @field_validator(
        "map_gate_excluded_workspaces", "costmap_deploy_workspaces", "costmap_moves_workspaces"
    )
    @classmethod
    def _gate_ids(cls, value: str, info: ValidationInfo) -> str:
        try:
            _workspace_ids(value)
        except ValueError as exc:
            raise ValueError(f"{info.field_name} must be comma-separated workspace ids") from exc
        return value

    def deploy_enabled(self, tenant_id: uuid.UUID) -> bool:
        """S5b deployment advice is on for this workspace: the flag is on and it is listed."""
        return self.costmap_deploy and tenant_id in _workspace_ids(self.costmap_deploy_workspaces)

    def moves_enabled(self, tenant_id: uuid.UUID) -> bool:
        """The architecture moves are on for this workspace: the flag is on and it is listed."""
        return self.costmap_moves and tenant_id in _workspace_ids(self.costmap_moves_workspaces)

    @field_validator(
        "billing_stripe_secret_key",
        "billing_stripe_webhook_secret",
        "billing_paystack_secret_key",
        "billing_paystack_webhook_secret",
    )
    @classmethod
    def _billing_secret(cls, value: SecretStr, info: ValidationInfo) -> SecretStr:
        """Test-mode API keys only (Stripe ``sk_test_``/``rk_test_``, Paystack ``sk_test_``),
        and ``whsec_`` webhook secrets; the refusal never quotes the value."""
        secret = value.get_secret_value()
        name = info.field_name or ""
        if not secret:
            return value
        if name.endswith("webhook_secret"):
            allowed: tuple[str, ...] = ("whsec_",)
        elif name.startswith("billing_stripe"):
            allowed = ("sk_test_", "rk_test_")
        else:
            allowed = ("sk_test_",)
        if not secret.startswith(allowed) or not re.fullmatch(r"[A-Za-z0-9_]{8,255}", secret):
            raise ValueError(
                f"{name} must start with {' or '.join(allowed)} (test mode only, ADR-032)"
            )
        return value

    @field_validator("billing_design_partners")
    @classmethod
    def _partner_ids(cls, value: str) -> str:
        try:
            _workspace_ids(value)
        except ValueError as exc:
            raise ValueError(
                "billing_design_partners must be comma-separated workspace ids"
            ) from exc
        return value

    @field_validator("billing_design_partner_until")
    @classmethod
    def _partner_until(cls, value: str) -> str:
        if value.strip():
            try:
                date.fromisoformat(value.strip())
            except ValueError as exc:
                raise ValueError(
                    "billing_design_partner_until must be a date (YYYY-MM-DD)"
                ) from exc
        return value.strip()

    @field_validator("billing_stripe_webhook_ips", "billing_paystack_webhook_ips")
    @classmethod
    def _webhook_ips(cls, value: str, info: ValidationInfo) -> str:
        try:
            found = _addresses(value)
        except ValueError as exc:
            raise ValueError(f"{info.field_name} must be comma-separated IP addresses") from exc
        if not found:
            raise ValueError(f"{info.field_name} must name at least one address")
        return value

    @field_validator("billing_past_due_grace_days")
    @classmethod
    def _grace_days(cls, value: int) -> int:
        if not 1 <= value <= 60:
            raise ValueError("billing_past_due_grace_days must be 1 to 60")
        return value

    def billing_webhook_ips(self, provider: str) -> frozenset[str]:
        """The addresses ``provider``'s webhooks may come from."""
        if provider == "stripe":
            return _addresses(self.billing_stripe_webhook_ips)
        if provider == "paystack":
            return _addresses(self.billing_paystack_webhook_ips)
        return frozenset()

    @property
    def design_partner_ids(self) -> tuple[uuid.UUID, ...]:
        return _workspace_ids(self.billing_design_partners)

    def billing_problems(self) -> list[str]:
        """Why billing cannot run in staging or production as configured (empty: it can)."""
        from cloudoptics.billing.catalogue import CatalogueError, parse

        # The Paystack webhook signing secret is optional (ADR-032 section 5): Paystack signs
        # with the secret key, which is required, until a signing secret is made.
        problems = [
            f"CLOUDOPTICS_{name.upper()} is not set"
            for name in (
                "billing_stripe_secret_key",
                "billing_stripe_webhook_secret",
                "billing_paystack_secret_key",
            )
            if not getattr(self, name).get_secret_value()
        ]
        if not self.platform_admins:
            # Every billing safety net ends in an email to staff (PR #228 review round 2, R3).
            problems.append(
                "CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is not set (billing alerts go to staff there)"
            )
        if not self.billing_catalogue_json:
            problems.append("the billing catalogue is the placeholder file (set the prices)")
        else:
            try:
                if parse(self.billing_catalogue_json).placeholder:
                    problems.append("the billing catalogue is marked placeholder")
            except CatalogueError as exc:
                problems.append(f"the billing catalogue is not usable: {exc}")
        return problems

    @field_validator("costmap_roundtrip_workspace")
    @classmethod
    def _roundtrip_id(cls, value: str) -> str:
        if len(_workspace_ids(value)) > 1:
            raise ValueError("costmap_roundtrip_workspace must be one workspace id")
        return value

    @property
    def roundtrip_workspace(self) -> uuid.UUID | None:
        """The workspace whose judge (a2) runs cap the translations; ``None`` when unset."""
        ids = _workspace_ids(self.costmap_roundtrip_workspace)
        return ids[0] if ids else None

    @field_validator("database_url", "app_database_url")
    @classmethod
    def _psycopg_driver(cls, url: str) -> str:
        """Accept plain ``postgresql://`` URLs (as DigitalOcean provides) for psycopg 3."""
        for prefix in ("postgresql://", "postgres://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url[len(prefix) :]
        return url

    @model_validator(mode="after")
    def _job_pool_sizes(self) -> Self:
        if self.jobs_pool_min_size > self.jobs_pool_max_size:
            # psycopg_pool: "max_size must be greater or equal than min_size"
            raise ValueError("jobs_pool_min_size must not be above jobs_pool_max_size")
        return self

    @model_validator(mode="after")
    def _ourside_alerts_where_deployed(self) -> Self:
        """The AWS access alert is on in staging and production unless set (#272 review N4)."""
        if "ourside_alerts" not in self.model_fields_set:
            self.ourside_alerts = self.environment in ("staging", "production")
        return self

    @model_validator(mode="after")
    def _guard_production(self) -> Self:
        if self.environment in ("staging", "production"):
            if self.auth_mode == "dev":
                raise ValueError(f"auth_mode=dev is not allowed in {self.environment}")
            if self.jobs_mode != "queue":
                raise ValueError(f"jobs_mode must be 'queue' in {self.environment}")
            if self.local_data_key == DEV_DATA_KEY and not self.kms_required:
                raise ValueError(f"the development data key is not allowed in {self.environment}")
            if self.billing_enabled and (problems := self.billing_problems()):
                raise ValueError(f"billing is on in {self.environment} but " + "; ".join(problems))
        if self.kms_required and not self.kms_key_id:
            raise ValueError("kms_required is set but CLOUDOPTICS_KMS_KEY_ID is not")
        return self

    @property
    def uses_roles_anywhere(self) -> bool:
        if self.broker_credentials == "auto":
            return bool(self.roles_anywhere_certificate)
        return self.broker_credentials == "roles_anywhere"

    def roles_anywhere_problems(self) -> list[str]:
        if not self.uses_roles_anywhere:
            return []
        missing = [
            f"CLOUDOPTICS_{name.upper()}"
            for name in (
                "roles_anywhere_certificate",
                "roles_anywhere_trust_anchor_arn",
                "roles_anywhere_profile_arn",
                "roles_anywhere_role_arn",
            )
            if not getattr(self, name)
        ]
        if not self.roles_anywhere_private_key.get_secret_value():
            missing.append("CLOUDOPTICS_ROLES_ANYWHERE_PRIVATE_KEY")
        return [f"{name} is not set (Roles Anywhere)" for name in missing]

    def require_aws_connection_settings(self) -> None:
        """In staging/production, refuse placeholder or foreign AWS connection settings.

        Customers deploy the template at these URLs (the resource template as an org-wide
        StackSet) and trust the principal, so they must be explicitly set to Cloudoptics'
        own bucket and role. The API and worker call this at start-up; the migrate job, which
        does not get these settings, does not.

        With the AWS access alert on (``ourside_alerts``), production also needs a staff
        address to email; staging starts without one, with a warning (#272 review S2).
        """
        if self.environment not in ("staging", "production"):
            return
        problems: list[str] = []
        if self.ourside_alerts and not self.platform_admins:
            if self.environment == "production":
                problems.append(
                    "CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is not set (the AWS access alert emails "
                    "staff there, docs/11g RB-34)"
                )
            else:
                log.warning(
                    "CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is not set: the AWS access alert emails "
                    "no one (docs/11g RB-34)"
                )
        arn = self.cloudoptics_principal_arn
        match = _PRINCIPAL_ARN.fullmatch(arn)
        if "cloudoptics_principal_arn" not in self.model_fields_set:
            problems.append("CLOUDOPTICS_CLOUDOPTICS_PRINCIPAL_ARN is not set")
        elif arn == PLACEHOLDER_PRINCIPAL_ARN or not match or match.group(1) == "0" * 12:
            problems.append("CLOUDOPTICS_CLOUDOPTICS_PRINCIPAL_ARN is not an IAM role ARN")
        elif arn.rsplit("/", 1)[-1] != BROKER_ROLE_NAMES[self.environment]:
            problems.append(
                f"CLOUDOPTICS_CLOUDOPTICS_PRINCIPAL_ARN must be {self.environment}'s broker role "
                f"{BROKER_ROLE_NAMES[self.environment]} (ADR-036)"
            )
        for field, name in (
            ("cfn_billing_template_url", "billing-role.yaml"),
            ("cfn_resource_template_url", "resource-role.yaml"),
        ):
            env = f"CLOUDOPTICS_{field.upper()}"
            url = getattr(self, field)
            if field not in self.model_fields_set:
                problems.append(f"{env} is not set")
            elif not _is_template_url(url, name):
                problems.append(
                    f"{env} must be https://cloudoptics-public-<account>.s3.<region>"
                    f".amazonaws.com/.../{name}"
                )
        problems += self.roles_anywhere_problems()
        if problems:
            raise StartupRefusedError(
                f"refusing to start in {self.environment}: " + "; ".join(problems)
            )


def _is_template_url(url: str, name: str) -> bool:
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.netloc == parts.hostname  # no user info, port or upper case
        and _TEMPLATE_HOST.fullmatch(parts.hostname or "") is not None
        and parts.path.startswith("/")
        and parts.path.endswith(f"/{name}")
        and not parts.query
        and not parts.fragment
    )


def _refusals(error: ValidationError) -> list[str]:
    """Each refused setting as a start-up refusal names it: its variable and our validator's
    words, or pydantic's message (which never quotes the input); a check over several settings
    names none (``_guard_production``)."""
    out = []
    for item in error.errors(include_url=False, include_input=False):
        loc = item.get("loc") or ()
        cause = (item.get("ctx") or {}).get("error")
        own = item.get("type") == "value_error" and isinstance(cause, ValueError)
        text = str(cause) if own else str(item.get("msg", ""))
        out.append(
            f"CLOUDOPTICS_{loc[0].upper()}: {text}" if loc and isinstance(loc[0], str) else text
        )
    return out


@lru_cache
def get_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        # The process ends here; the logs show a ValidationError as its type only, so the
        # refusal says which setting to fix in words that quote no value (RB-18).
        raise StartupRefusedError("settings refused: " + "; ".join(_refusals(exc))) from exc
