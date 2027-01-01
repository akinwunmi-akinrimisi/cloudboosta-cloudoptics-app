"""Provision a Cloudoptics environment on DigitalOcean (ADR-013; production: ADR-036).

Idempotent: each step looks for the resource by name before creating it, so the script can
be re-run safely. Secrets (database passwords, generated keys) are never printed.

    python infra/digitalocean/provision.py database        # project, PostgreSQL, db, app user
    python infra/digitalocean/provision.py app [--branch B] # create or update the App Platform app
    python infra/digitalocean/provision.py status          # summary of what exists
    python infra/digitalocean/provision.py release         # production: the release it runs
    python infra/digitalocean/provision.py public-url      # the environment's public address

DEPLOY_ENVIRONMENT picks the environment: ``staging`` (the default, infra/digitalocean/app.yaml)
or ``production`` (app.production.yaml, ADR-036). Production lives in its own DigitalOcean
team: a token of one environment that can see the other environment's app or database is
refused, because DigitalOcean tokens reach every resource of their team (scopes are per
resource type, never per resource). Production runs a pinned release: RELEASE_COMMIT (the
commit, whose static sites App Platform builds from the branch ``production/<commit>``) and
RELEASE_DIGEST (the signed image digest of that commit, checked by the workflow before this
script runs). PUBLIC_HOST is production's public host name (a GitHub variable): it must not be
staging's host, so staging moves first (ADR-036, domain options).

Reads the API token from DIGITALOCEAN_TOKEN (or Digital_Ocean_Token). With ALERT_EMAILS
(comma-separated; each must be a member of the DigitalOcean team), ``app`` also sends every
alert rule of the spec to those addresses and keeps the uptime checks on / and /api/readyz
(WBS OPS-7, docs/11g RB-05). Without it the alert rules exist but recipients are left as
they are, and no uptime checks are created.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, NamedTuple

API = "https://api.digitalocean.com/v2"
REGION = "lon1"
DB_NAME = "cloudoptics"
DB_APP_USER = "cloudoptics_app"
HERE = Path(__file__).resolve().parent


class Environment(NamedTuple):
    """Everything that differs between staging and production on DigitalOcean."""

    name: str
    project: str
    #: The DigitalOcean project's "environment" field.
    project_environment: str
    db_cluster: str
    #: The PostgreSQL node size (ADR-029 counts its connections, test_connection_budget.py).
    db_size: str
    app_name: str
    spec: Path
    tags: tuple[str, ...]
    #: Images by digest and static sites from production/<commit>: a release, never "main".
    pinned_release: bool
    #: Storage autoscaling of the database (ADR-028 §7.1): on for production.
    db_storage_autoscale: bool


ENVIRONMENTS = {
    "staging": Environment(
        name="staging",
        project="Cloudoptics",
        project_environment="Staging",
        db_cluster="cloudoptics-pg",
        db_size="db-s-1vcpu-1gb",
        app_name="cloudoptics-staging",
        spec=HERE / "app.yaml",
        tags=("cloudoptics", "staging"),
        pinned_release=False,
        db_storage_autoscale=False,
    ),
    # ADR-036: 2 GiB (47 connections, room for an old worker beside the new one during a deploy,
    # ADR-029 §3; the smallest size that takes a standby node).
    "production": Environment(
        name="production",
        project="Cloudoptics Production",
        project_environment="Production",
        db_cluster="cloudoptics-production-pg",
        db_size="db-s-1vcpu-2gb",
        app_name="cloudoptics-production",
        spec=HERE / "app.production.yaml",
        tags=("cloudoptics", "production"),
        pinned_release=True,
        db_storage_autoscale=True,
    ),
}

# The selected environment; use_environment() sets these (restore_test.py reads them too).
ENV: Environment
PROJECT: str
DB_CLUSTER: str
APP_NAME: str
SPEC: Path


def use_environment(name: str) -> Environment:
    """Select the environment every function below works on."""
    global ENV, PROJECT, DB_CLUSTER, APP_NAME, SPEC
    if name not in ENVIRONMENTS:
        sys.exit(f"DEPLOY_ENVIRONMENT must be one of {sorted(ENVIRONMENTS)}, not {name!r}")
    ENV = ENVIRONMENTS[name]
    PROJECT, DB_CLUSTER, APP_NAME, SPEC = ENV.project, ENV.db_cluster, ENV.app_name, ENV.spec
    return ENV


use_environment(os.environ.get("DEPLOY_ENVIRONMENT") or "staging")


def other_environments() -> list[Environment]:
    return [e for e in ENVIRONMENTS.values() if e.name != ENV.name]


def _token() -> str:
    token = os.environ.get("DIGITALOCEAN_TOKEN") or os.environ.get("Digital_Ocean_Token")  # noqa: SIM112 - name as set in the environment
    if not token:
        sys.exit("Set DIGITALOCEAN_TOKEN")
    return token


def call(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    req = urllib.request.Request(  # noqa: S310 - fixed https API host
        f"{API}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as res:  # noqa: S310
            raw = res.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        sys.exit(f"{method} {path} failed: {exc.code} {detail}")
    return json.loads(raw) if raw else {}


def mask(value: str) -> None:
    """Hide a value in the public Actions log (production's ids and addresses)."""
    if os.environ.get("GITHUB_ACTIONS") == "true" and value:
        print(f"::add-mask::{value}")


def refuse_shared_team() -> None:
    """Production and staging never share a DigitalOcean team (ADR-036): a token sees every
    app and database of its team, so seeing the other environment's means it could change it.
    The other environment's resources are its app and cluster names and anything named after
    them (restore-test clusters ``<cluster>-restore-test-...``), and clusters with its tag. A
    list the token may not read is a refusal too (``call`` exits on any HTTP error)."""
    apps = [a["spec"]["name"] for a in call("GET", "/apps?per_page=200").get("apps") or []]
    clusters = call("GET", "/databases").get("databases") or []
    for other in other_environments():
        seen = sorted(
            {name for name in apps if name.startswith(other.app_name)}
            | {
                c["name"]
                for c in clusters
                if c["name"].startswith(other.db_cluster) or other.name in (c.get("tags") or [])
            }
        )
        if seen:
            sys.exit(
                f"refusing: this token also sees {other.name}'s {', '.join(seen)}. Staging and "
                "production live in separate DigitalOcean teams (ADR-036); use the token of "
                f"{ENV.name}'s team."
            )


def ensure_project() -> str:
    for p in call("GET", "/projects?per_page=200")["projects"]:
        if p["name"] == PROJECT:
            return str(p["id"])
    p = call(
        "POST",
        "/projects",
        {
            "name": PROJECT,
            "purpose": "Web Application",
            "environment": ENV.project_environment,
            "description": "Cloudoptics by Cloudboosta: AWS cost optimisation",
        },
    )["project"]
    print(f"created project {PROJECT}")
    return str(p["id"])


def find_cluster() -> dict[str, Any] | None:
    for c in call("GET", "/databases").get("databases") or []:
        if c["name"] == DB_CLUSTER:
            return c
    return None


def ensure_database(wait: bool = True) -> dict[str, Any]:
    refuse_shared_team()
    project_id = ensure_project()
    cluster = find_cluster()
    if cluster is None:
        cluster = call(
            "POST",
            "/databases",
            {
                "name": DB_CLUSTER,
                "engine": "pg",
                "version": "16",
                "region": REGION,
                "size": ENV.db_size,
                "num_nodes": 1,
                "project_id": project_id,
                "tags": list(ENV.tags),
            },
        )["database"]
        print(f"created PostgreSQL cluster {DB_CLUSTER} (provisioning takes a few minutes)")
    while wait and cluster["status"] != "online":
        print(f"  cluster status: {cluster['status']} ...")
        time.sleep(30)
        cluster = call("GET", f"/databases/{cluster['id']}")["database"]
    if cluster["status"] == "online":
        cid = cluster["id"]
        if DB_NAME not in {d["name"] for d in call("GET", f"/databases/{cid}/dbs")["dbs"]}:
            call("POST", f"/databases/{cid}/dbs", {"name": DB_NAME})
            print(f"created database {DB_NAME}")
        if DB_APP_USER not in {u["name"] for u in call("GET", f"/databases/{cid}/users")["users"]}:
            call("POST", f"/databases/{cid}/users", {"name": DB_APP_USER})
            print(f"created database user {DB_APP_USER}")
        configure_database(cluster)
    return cluster


#: Storage autoscaling (DigitalOcean, "How to Resize Clusters"): add 10 GiB when the disk is
#: 80% full, "without downtime". Each step bills $0.215 per GiB a month per node (pricing).
AUTOSCALE = {"storage": {"enabled": True, "threshold_percent": 80, "increment_gib": 10}}
#: DB_STANDBY: "on" adds one standby node (automatic failover; 2 GiB plans and up), "off"
#: removes it, anything else leaves the cluster as it is. A standby bills as much as the primary.
STANDBY_NODES = {"on": 2, "off": 1}


def configure_database(cluster: dict[str, Any]) -> None:
    if ENV.db_storage_autoscale:
        call("PUT", f"/databases/{cluster['id']}/autoscale", AUTOSCALE)
    wanted = STANDBY_NODES.get((os.environ.get("DB_STANDBY") or "unchanged").lower())
    if wanted is None or int(cluster.get("num_nodes") or 1) == wanted:
        return
    if not ENV.pinned_release:
        sys.exit("DB_STANDBY is a production setting (staging's 1 GiB node takes no standby)")
    call(
        "PUT",
        f"/databases/{cluster['id']}/resize",
        {"size": cluster["size"], "num_nodes": wanted},
    )
    print(f"database: {'adding a standby node' if wanted == 2 else 'removing the standby node'}")


def _url(conn: dict[str, Any], user: str, password: str) -> str:
    return f"postgresql://{user}:{password}@{conn['host']}:{conn['port']}/{DB_NAME}?sslmode=require"


def app_secrets(cluster: dict[str, Any]) -> dict[str, str]:
    """Database URLs and a fresh data key. Only used to fill SECRET env vars in the spec."""
    cid = cluster["id"]
    users = {u["name"]: u for u in call("GET", f"/databases/{cid}/users")["users"]}
    # App Platform apps are not in the database VPC, so use the public host; the database
    # firewall (set below) admits only this app, and connections require TLS.
    conn = cluster["connection"]
    return {
        "OWNER_DATABASE_URL": _url(conn, "doadmin", users["doadmin"]["password"]),
        "APP_DATABASE_URL": _url(conn, DB_APP_USER, users[DB_APP_USER]["password"]),
        "LOCAL_DATA_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
    }


# Settings that come from the deploy environment (GitHub Actions, staging-setup.yml and
# production-setup.yml) rather than from the app spec. Plain values are visible in the App
# Platform console; secrets are stored encrypted. When a run does not supply one, the value
# already on the app is kept.
#
# Where a setting belongs (SETTINGS-CARRY, docs/11g RB-18): the same in every environment and
# public (tuning, public URLs, switches listed in test_provision.SPEC_SWITCHES) -> both app
# specs, through a reviewed PR (ADR-036 keeps them equal); different per environment, secret,
# or addresses -> a GitHub secret or variable of the environment, carried by these maps
# (production's names start PRODUCTION_; test_provision.py checks both workflows). App
# Platform keeps console values in the app spec and every run sends the whole spec: a setting
# typed in the DigitalOcean console that neither the spec nor these maps name is wiped by the
# next Staging setup or Production setup run (the run's log names it).
#
# Feature switches each environment turns on by itself: a plain GitHub variable (staging NAME,
# production PRODUCTION_NAME) set to true or false, then that environment's setup run. Never
# set: the setting is not on the app and the code default (off) applies. Deleting the variable
# keeps the value on the app, so `false` is how a switch goes off.
RUNTIME_SWITCHES = {
    "CLOUDOPTICS_JIRA_ISSUES": "JIRA_ISSUES",  # ADR-033 §8
    "CLOUDOPTICS_COSTMAP_MOVES": "COSTMAP_MOVES",  # ADR-023 §6 (5b-MOVES)
    "CLOUDOPTICS_DATA_LOCATION": "DATA_LOCATION",  # ADR-035
    "CLOUDOPTICS_FX_STALE_ALERTS": "FX_STALE_ALERTS",  # ADR-010
    "CLOUDOPTICS_MAPPING_RELOAD_ENABLED": "MAPPING_RELOAD_ENABLED",  # ADR-035 (MAP-RELOAD)
    "CLOUDOPTICS_NARRATIVE_ENABLED": "NARRATIVE_ENABLED",  # ADR-024, owner action O11
    "CLOUDOPTICS_WEEKLY_REVIEW": "WEEKLY_REVIEW",  # ADR-038 §1
    "CLOUDOPTICS_SPIKE_WARNING": "SPIKE_WARNING",  # ADR-039 (4b-ALR)
    "CLOUDOPTICS_BILLING_ENABLED": "BILLING_ENABLED",  # ADR-032 §11 (billing, test mode)
}
RUNTIME_PLAIN = {
    "CLOUDOPTICS_AWS_BROKER_ROLE_ARN": "CLOUDOPTICS_AWS_BROKER_ROLE_ARN",
    "CLOUDOPTICS_CLOUDOPTICS_PRINCIPAL_ARN": "CLOUDOPTICS_AWS_BROKER_ROLE_ARN",
    "CLOUDOPTICS_CFN_BILLING_TEMPLATE_URL": "CLOUDOPTICS_CFN_BILLING_TEMPLATE_URL",
    "CLOUDOPTICS_CFN_RESOURCE_TEMPLATE_URL": "CLOUDOPTICS_CFN_RESOURCE_TEMPLATE_URL",
    "CLOUDOPTICS_WORKOS_CLIENT_ID": "WORKOS_CLIENT_ID",
    "CLOUDOPTICS_EMAIL_FROM": "POSTMARK_FROM",
    # ADR-007: how the broker gets its AWS credentials, and the KMS key for secrets.
    "CLOUDOPTICS_BROKER_CREDENTIALS": "CLOUDOPTICS_BROKER_CREDENTIALS",
    "CLOUDOPTICS_ROLES_ANYWHERE_TRUST_ANCHOR_ARN": "CLOUDOPTICS_ROLES_ANYWHERE_TRUST_ANCHOR_ARN",
    "CLOUDOPTICS_ROLES_ANYWHERE_PROFILE_ARN": "CLOUDOPTICS_ROLES_ANYWHERE_PROFILE_ARN",
    "CLOUDOPTICS_ROLES_ANYWHERE_ROLE_ARN": "CLOUDOPTICS_ROLES_ANYWHERE_ROLE_ARN",
    "CLOUDOPTICS_ROLES_ANYWHERE_CERTIFICATE": "CLOUDOPTICS_ROLES_ANYWHERE_CERTIFICATE",
    "CLOUDOPTICS_KMS_KEY_ID": "CLOUDOPTICS_KMS_KEY_ID",
    "CLOUDOPTICS_KMS_REQUIRED": "CLOUDOPTICS_KMS_REQUIRED",
    # ADR-020: the Cloudoptics Entra app and its certificate (infra/azure/entra_certificate.py).
    "CLOUDOPTICS_AZURE_CLIENT_ID": "CLOUDOPTICS_AZURE_CLIENT_ID",
    "CLOUDOPTICS_AZURE_CERTIFICATE": "CLOUDOPTICS_AZURE_CERTIFICATE",
    # ADR-021: the "Connect DigitalOcean" OAuth application (API -> OAuth Applications).
    "CLOUDOPTICS_DO_OAUTH_CLIENT_ID": "CLOUDOPTICS_DO_OAUTH_CLIENT_ID",
    # ADR-019: the Google Cloud side printed by infra/gcp/setup.sh. None of it is secret.
    "CLOUDOPTICS_GCP_WORKLOAD_PROVIDER": "CLOUDOPTICS_GCP_WORKLOAD_PROVIDER",
    "CLOUDOPTICS_GCP_SERVICE_ACCOUNT_PROJECT": "CLOUDOPTICS_GCP_SERVICE_ACCOUNT_PROJECT",
    # ADR-033 §8: this environment's own Atlassian OAuth 2.0 (3LO) app (never another's).
    "CLOUDOPTICS_JIRA_CLIENT_ID": "JIRA_CLIENT_ID",
    # Workspace ids kept by staff, different in each environment: the map exit gate's
    # exclusions (ADR-023 S4-F2), deployment advice (ADR-024, O9), the architecture moves
    # (5b-MOVES) and the workspace whose round-trip judge caps confidence (ADR-024 I1). Plain
    # on the app, but read from GitHub secrets only: GitHub prints each step's env in the
    # public log and masks only secrets, and production's lists name pilot customers.
    "CLOUDOPTICS_MAP_GATE_EXCLUDED_WORKSPACES": "MAP_GATE_EXCLUDED_WORKSPACES",
    "CLOUDOPTICS_COSTMAP_DEPLOY_WORKSPACES": "COSTMAP_DEPLOY_WORKSPACES",
    "CLOUDOPTICS_COSTMAP_MOVES_WORKSPACES": "COSTMAP_MOVES_WORKSPACES",
    "CLOUDOPTICS_COSTMAP_ROUNDTRIP_WORKSPACE": "COSTMAP_ROUNDTRIP_WORKSPACE",
    # ADR-032 §10: billing's catalogue (the vendors' price ids and plan codes, public: a
    # variable) and the design partners (PRD §7): their workspace ids, read from a secret only,
    # as the lists above (they name pilot customers), and the last free day (a variable).
    "CLOUDOPTICS_BILLING_CATALOGUE_JSON": "BILLING_CATALOGUE_JSON",
    "CLOUDOPTICS_BILLING_DESIGN_PARTNERS": "BILLING_DESIGN_PARTNERS",
    "CLOUDOPTICS_BILLING_DESIGN_PARTNER_UNTIL": "BILLING_DESIGN_PARTNER_UNTIL",
    **RUNTIME_SWITCHES,
}
RUNTIME_SECRET = {
    "AWS_ACCESS_KEY_ID": "BROKER_AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY": "BROKER_AWS_SECRET_ACCESS_KEY",
    "CLOUDOPTICS_WORKOS_API_KEY": "WORKOS_API_KEY",
    "CLOUDOPTICS_POSTMARK_SERVER_TOKEN": "POSTMARK_API",
    "CLOUDOPTICS_ROLES_ANYWHERE_PRIVATE_KEY": "CLOUDOPTICS_ROLES_ANYWHERE_PRIVATE_KEY",
    "CLOUDOPTICS_AZURE_PRIVATE_KEY": "CLOUDOPTICS_AZURE_PRIVATE_KEY",
    "CLOUDOPTICS_DO_OAUTH_CLIENT_SECRET": "CLOUDOPTICS_DO_OAUTH_CLIENT_SECRET",
    # Cloudoptics staff (exchange rates, the staff console): addresses, so a secret, masked in
    # the public log. Kept across runs like the rest once set.
    "CLOUDOPTICS_PLATFORM_ADMIN_EMAILS": "PLATFORM_ADMIN_EMAILS",
    # ADR-010: who gets the stale-rate alert (addresses; empty: the staff above).
    "CLOUDOPTICS_FX_RATE_OWNER_EMAILS": "FX_RATE_OWNER_EMAILS",
    # ADR-010: the reference rate feed. A keyed feed carries its key in the URL path
    # (ExchangeRate-API: /v6/<key>/latest/USD), so it is a secret, never a spec value.
    "CLOUDOPTICS_FX_FEED_URL": "FX_FEED_URL",
    # ADR-033 §8: the Atlassian app's client secret.
    "CLOUDOPTICS_JIRA_CLIENT_SECRET": "JIRA_CLIENT_SECRET",
    # The report's wording by Claude (ADR-024, owner action O11); unused while
    # CLOUDOPTICS_NARRATIVE_ENABLED is off. Not ANTHROPIC_API_KEY: the Claude GitHub App's
    # setup asks for a repository secret of that name (CI's own key), and Staging setup would
    # read it whenever its environment held none. Production: PRODUCTION_ANTHROPIC_API_KEY.
    "CLOUDOPTICS_ANTHROPIC_API_KEY": "CLOUDOPTICS_ANTHROPIC_API_KEY",
    # ADR-032 §10: Stripe's and Paystack's test keys and webhook secrets. The Paystack webhook
    # signing secret is optional (ADR-032 §5): kept only after a test-mode webhook signed with
    # it was accepted on staging (docs/11g RB-26).
    "CLOUDOPTICS_BILLING_STRIPE_SECRET_KEY": "BILLING_STRIPE_SECRET_KEY",
    "CLOUDOPTICS_BILLING_STRIPE_WEBHOOK_SECRET": "BILLING_STRIPE_WEBHOOK_SECRET",
    "CLOUDOPTICS_BILLING_PAYSTACK_SECRET_KEY": "BILLING_PAYSTACK_SECRET_KEY",
    "CLOUDOPTICS_BILLING_PAYSTACK_WEBHOOK_SECRET": "BILLING_PAYSTACK_WEBHOOK_SECRET",
}
#: Every setting the runs manage on the API and the worker (supplied, or kept as it is).
MANAGED = {*RUNTIME_PLAIN, *RUNTIME_SECRET, "CLOUDOPTICS_CFN_QUICK_CREATE_ENABLED"}
#: Comma-separated values. GitHub masks a secret only as the whole string ("largely relies on
#: finding an exact match"), so each item is masked on its own too, before anything prints.
LIST_SOURCES = (
    "PLATFORM_ADMIN_EMAILS",
    "FX_RATE_OWNER_EMAILS",
    "ALERT_EMAILS",
    "MAP_GATE_EXCLUDED_WORKSPACES",
    "COSTMAP_DEPLOY_WORKSPACES",
    "COSTMAP_MOVES_WORKSPACES",
    "BILLING_DESIGN_PARTNERS",
)
RUNTIME_COMPONENTS = ("api", "worker")
# Taken off the app when bootstrap.py reports BROKER_USER_DELETED: the user's key is dead.
BROKER_USER_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")


def mask_list(value: str) -> None:
    """Mask a comma-separated value whole and item by item (an item split out of it later
    would not match the whole string)."""
    mask(value)
    for item in value.split(","):
        mask(item.strip())


#: How the app reads a boolean setting (pydantic: "a string, which when converted to lowercase
#: is one of" these; nothing else, not even with spaces around it). test_provision.py checks
#: this against the app's Settings.
APP_FALSE = ("0", "off", "f", "false", "n", "no")
APP_TRUE = ("1", "on", "t", "true", "y", "yes")


def app_bool(value: str) -> bool | None:
    """``value`` as the app's Settings reads a boolean, or None when the app refuses it."""
    folded = value.lower() if value.isascii() else value
    return True if folded in APP_TRUE else False if folded in APP_FALSE else None


def read_switches(
    level: str,
    entries: dict[str, dict[str, Any]],
    supplied: dict[str, dict[str, str]],
    written: list[str],
    refused: list[str],
) -> dict[str, dict[str, Any]]:
    """``entries`` (kept from the app) with each switch read as the app reads it: written back
    as true or false (named in ``written``), or left out when the app would refuse it (named
    in ``refused``: it could not start with it, so no running deployment has it, and the
    switch is off). An encrypted value cannot be read and is kept as it is; a supplied one
    replaces it anyway. Names only."""
    read: dict[str, dict[str, Any]] = {}
    for key, env in entries.items():
        value = "" if env.get("value") is None else str(env["value"])
        if (
            key in RUNTIME_SWITCHES
            and key not in supplied
            and env.get("type") != "SECRET"
            and value not in ("true", "false")
        ):
            parsed = app_bool(value)
            if parsed is None:
                refused.append(f"{level}:{key}")
                continue
            env = {**env, "value": "true" if parsed else "false"}
            written.append(f"{level}:{key}")
        read[key] = env
    return read


def warn(text: str) -> None:
    """A warning in the Actions log (names only, never values)."""
    prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") == "true" else "warning: "
    print(f"{prefix}{text}")


def supplied_settings() -> dict[str, dict[str, str]]:
    """The settings this run's environment supplies, as App Platform env entries."""
    for source in LIST_SOURCES:
        mask_list(os.environ.get(source) or "")
    supplied: dict[str, dict[str, str]] = {}
    for key, source in RUNTIME_PLAIN.items():
        if os.environ.get(source):
            value = os.environ[source]
            if key in RUNTIME_SWITCHES:
                value = value.strip().lower()
                if value not in ("true", "false"):
                    sys.exit(f"{source} must be true or false (docs/11g RB-18)")
            supplied[key] = {"key": key, "value": value, "scope": "RUN_TIME"}
    for key, source in RUNTIME_SECRET.items():
        if os.environ.get(source):
            supplied[key] = {
                "key": key,
                "value": os.environ[source],
                "type": "SECRET",
                "scope": "RUN_TIME",
            }
    if "CLOUDOPTICS_CFN_BILLING_TEMPLATE_URL" in supplied:
        supplied["CLOUDOPTICS_CFN_QUICK_CREATE_ENABLED"] = {
            "key": "CLOUDOPTICS_CFN_QUICK_CREATE_ENABLED",
            "value": "true",
            "scope": "RUN_TIME",
        }
    return supplied


def apply_runtime_config(spec: dict[str, Any], current: dict[str, Any] | None) -> list[str]:
    """Put the supplied settings, and the managed ones already on the app, on the API and the
    worker. Returns the live settings this names itself (``level:KEY``: moved from the app's
    level, or a switch taken off), which the removal report leaves out."""
    supplied = supplied_settings()
    managed = MANAGED
    live = current or {}
    written: list[str] = []
    refused: list[str] = []
    # A managed setting typed under App-Level Environment Variables reaches every component,
    # the static sites' builds too ("accessible to all components at both build and runtime",
    # DigitalOcean). It moves onto the API and the worker with its type (a secret stays one)
    # and scope RUN_TIME; the spec, built from app.yaml, has no app-level copy. A component's
    # own value wins over it, as on App Platform. DigitalOcean does not say whether an
    # encrypted value may change level; if App Platform refused one, /apps/propose fails
    # before anything is changed. Only a value the running app could see moves: scope
    # RUN_TIME or RUN_AND_BUILD_TIME (App Platform's default). A BUILD_TIME one never reached
    # the app; moving it would turn on what was never on, so it is left out and named as
    # removed.
    at_app_level = {
        e["key"]: {**{k: v for k, v in e.items() if k != "scope"}, "scope": "RUN_TIME"}
        for e in live.get("envs") or []
        if e["key"] in managed
        and e.get("scope", "RUN_AND_BUILD_TIME") in ("RUN_TIME", "RUN_AND_BUILD_TIME")
    }
    app_level = read_switches("(app)", at_app_level, supplied, written, refused)
    previous: dict[str, dict[str, dict[str, Any]]] = {}
    for comp in live.get("services", []) + live.get("workers", []):
        kept = {e["key"]: e for e in comp.get("envs", []) if e["key"] in managed}
        if comp["name"] in RUNTIME_COMPONENTS:
            kept = read_switches(comp["name"], kept, supplied, written, refused)
        previous[comp["name"]] = kept
    dropped = BROKER_USER_KEYS if os.environ.get("BROKER_USER_DELETED") == "true" else ()
    for comp in spec.get("services", []) + spec.get("workers", []):
        if comp["name"] not in RUNTIME_COMPONENTS:
            continue
        merged = {**app_level, **previous.get(comp["name"], {}), **supplied}
        for key in dropped:
            merged.pop(key, None)
        comp["envs"] = [e for e in comp.get("envs", []) if e["key"] not in merged]
        comp["envs"] += list(merged.values())
    moved = sorted(key for key in app_level if key not in dropped)
    if supplied:
        print("runtime config supplied:", ", ".join(sorted(supplied)))
    if moved:
        print("moved from the app's level to api and worker (scope RUN_TIME):", ", ".join(moved))
    if written:
        print(
            "switch values written back as true or false, read as the app reads them:",
            ", ".join(sorted(written)),
        )
    if refused:
        # A switch must be true or false: set its GitHub variable (docs/11g RB-18).
        warn(
            "switch values the app would refuse, taken off the app (off until the GitHub "
            f"variable says true): {', '.join(sorted(refused))}"
        )
    if dropped:
        print("removed the deleted broker user's key:", ", ".join(dropped))
    return sorted({f"(app):{key}" for key in at_app_level} | set(refused))


def _envs_by_level(s: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    """Each level's env entries by key: ``(app)`` and every component."""
    found = {"(app)": {e["key"]: e for e in s.get("envs") or []}}
    for kind in ("services", "workers", "jobs", "static_sites"):
        for comp in s.get(kind) or []:
            found[comp["name"]] = {e["key"]: e for e in comp.get("envs") or []}
    return found


def settings_dropped(spec: dict[str, Any], current: dict[str, Any] | None) -> list[str]:
    """The settings the live app has and ``spec`` leaves out (``component:KEY``; ``(app)`` for
    app-level ones): typed in the console, or taken out of the spec. Names only, never values."""
    if not current:
        return []
    new = _envs_by_level(spec)
    return sorted(
        f"{name}:{key}"
        for name, old in _envs_by_level(current).items()
        for key in old.keys() - new.get(name, {}).keys()
    )


def settings_reverted(spec: dict[str, Any], current: dict[str, Any] | None) -> list[str]:
    """Plain settings ``spec`` sets whose live value differs: a console change the run puts
    back (``component:KEY``). Names only. Secrets are left out (App Platform returns them
    encrypted, so they always differ), and so are managed settings (GitHub's or kept)."""
    if not current:
        return []
    live = _envs_by_level(current)

    def text(env: dict[str, Any]) -> str:
        return "" if env.get("value") is None else str(env["value"])

    return sorted(
        f"{name}:{key}"
        for name, entries in _envs_by_level(spec).items()
        for key, env in entries.items()
        if key not in MANAGED
        and env.get("type") != "SECRET"
        and key in live.get(name, {})
        and text(live[name][key]) != text(env)
    )


def find_app() -> dict[str, Any] | None:
    for a in call("GET", "/apps?per_page=200").get("apps") or []:
        if a["spec"]["name"] == APP_NAME:
            return a
    return None


def render_spec(values: dict[str, str], path: Path | None = None) -> dict[str, Any]:
    import yaml  # PyYAML, available in the dev environment

    text = (path or SPEC).read_text()
    for key, value in values.items():
        text = text.replace(f"__{key}__", value)
    spec: dict[str, Any] = yaml.safe_load(text)
    return spec


#: A placeholder render_spec did not fill (``__NAME__``): never sent to App Platform.
PLACEHOLDER = re.compile(r"__[A-Z][A-Z0-9_]*__")
COMMIT = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
HOST = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
RELEASE_BRANCH_PREFIX = "production/"


def primary_host(spec: dict[str, Any]) -> str:
    hosts = [d["domain"] for d in spec.get("domains", []) if d.get("type") == "PRIMARY"]
    if len(hosts) != 1:
        sys.exit("the app spec must have exactly one PRIMARY domain")
    return str(hosts[0])


def staging_host() -> str:
    """Staging's host, read from its spec (never typed twice)."""
    return primary_host(render_spec({}, ENVIRONMENTS["staging"].spec))


def staging_hosts() -> set[str]:
    """Every host staging's spec claims: its primary domain and any alias."""
    spec = render_spec({}, ENVIRONMENTS["staging"].spec)
    return {str(d["domain"]).lower() for d in spec.get("domains", [])}


def public_host() -> str:
    if not ENV.pinned_release:
        return staging_host()
    host = (os.environ.get("PUBLIC_HOST") or "").strip().lower()
    if not HOST.fullmatch(host):
        sys.exit("Set PUBLIC_HOST to production's host name (ADR-036 domain decision)")
    if host in staging_hosts():
        sys.exit(
            f"refusing: PUBLIC_HOST {host} is one of staging's hosts. Move staging to its own "
            "host first and drop the old one from staging's spec (ADR-036 option A, docs/11g "
            "RB-25), then give production this one."
        )
    return host


def public_url() -> str:
    return f"https://{public_host()}"


def release_from_env() -> tuple[str, str]:
    """The release production runs: a commit and its signed image digest (deploy-production)."""
    commit = (os.environ.get("RELEASE_COMMIT") or "").strip()
    digest = (os.environ.get("RELEASE_DIGEST") or "").strip()
    if not COMMIT.fullmatch(commit):
        sys.exit("Set RELEASE_COMMIT to the 40-character commit being released")
    if not DIGEST.fullmatch(digest):
        sys.exit("Set RELEASE_DIGEST to the verified image digest (sha256:...)")
    return commit, digest


def live_release(app: dict[str, Any]) -> tuple[str, str] | None:
    """The commit and image digest an app spec (or deployment spec) runs, if pinned."""
    spec = app.get("spec") or {}
    digests = {
        (c.get("image") or {}).get("digest")
        for kind in ("services", "workers", "jobs")
        for c in spec.get(kind, [])
    }
    branches = {(s.get("git") or {}).get("branch") for s in spec.get("static_sites", [])}
    if len(digests) != 1 or len(branches) != 1:
        return None
    digest, branch = digests.pop(), branches.pop()
    if not (digest and branch and branch.startswith(RELEASE_BRANCH_PREFIX)):
        return None
    commit = branch.removeprefix(RELEASE_BRANCH_PREFIX)
    if not (COMMIT.fullmatch(commit) and DIGEST.fullmatch(digest)):
        return None
    return commit, digest


def deployments(app_id: str) -> list[dict[str, Any]]:
    """The app's deployments, newest first."""
    found: list[dict[str, Any]] = (
        call("GET", f"/apps/{app_id}/deployments?per_page=20").get("deployments") or []
    )
    return found


#: Seconds to wait for App Platform to start a deployment after a spec update before starting
#: one explicitly (an unchanged spec starts none).
START_GRACE_S = 120
POLL_S = 20


def wait_for_deployment(
    app_id: str, before: str | None, minutes: int = 25, sleep: Any = time.sleep
) -> str:
    """Wait until a deployment newer than ``before`` is live, and return its id. ``before``
    is the newest deployment before the change, so an older live one never counts."""
    polls = minutes * 60 // POLL_S
    started_one = False
    for n in range(polls):
        latest = (deployments(app_id)[:1] or [{}])[0]
        if latest.get("id") and latest["id"] != before:
            phase = latest.get("phase")
            print(f"  deployment phase: {phase}")
            if phase == "ACTIVE":
                return str(latest["id"])
            if phase in ("ERROR", "CANCELED", "SUPERSEDED"):
                sys.exit(f"the deployment ended {phase} (App Platform: Activity; docs/11g RB-25)")
        elif not started_one and n * POLL_S >= START_GRACE_S:
            # The spec was unchanged, so App Platform started nothing: deploy it explicitly.
            call("POST", f"/apps/{app_id}/deployments", {"force_build": True})
            started_one = True
        sleep(POLL_S)
    sys.exit(f"no live deployment after {minutes} minutes")


def wait_and_report(
    app_id: str, before: str | None, expected_commit: str, expected_digest: str
) -> None:
    """Wait for the deployment, check the live spec runs exactly the release (commit and image
    digest), then hand the app's address to the smoke test (masked)."""
    wait_for_deployment(app_id, before)
    app = call("GET", f"/apps/{app_id}")["app"]
    url = str(app.get("default_ingress") or app.get("live_url") or "").rstrip("/")
    if not url.startswith("https://"):
        sys.exit("App Platform gave the app no https address")
    mask(url)
    if live_release(app) != (expected_commit, expected_digest):
        sys.exit("the app's spec does not name the expected release (commit and image digest)")
    emit({"DEFAULT_URL": url})


def rollback_plan(app: dict[str, Any], deployment_id: str | None) -> dict[str, str]:
    """The deployment to roll back to: ``deployment_id``, or the newest earlier deployment that
    ran another release and that App Platform accepts for a rollback (it keeps the ten most
    recent successful ones). Its spec gives the exact digest and release branch it ran."""
    current = live_release(app)
    if current is None:
        sys.exit(f"{APP_NAME} runs no pinned release: nothing to roll back from")
    active = (app.get("active_deployment") or {}).get("id")
    seen_active = False
    for dep in deployments(app["id"]):
        if dep["id"] == active:
            seen_active = True
            continue
        if deployment_id and dep["id"] != deployment_id:
            continue
        if not deployment_id and (not seen_active or dep.get("phase") != "SUPERSEDED"):
            continue
        release = live_release(dep)
        if release is None or release == current:
            if deployment_id:
                sys.exit("that deployment ran no other pinned release")
            continue
        check = call(
            "POST",
            f"/apps/{app['id']}/rollback/validate",
            {"deployment_id": dep["id"], "skip_pin": True},
        )
        if not check.get("valid"):
            if deployment_id:
                sys.exit(f"App Platform will not roll back to that deployment: {check}")
            continue
        return {
            "TARGET_DEPLOYMENT": str(dep["id"]),
            "TARGET_COMMIT": release[0],
            "TARGET_DIGEST": release[1],
            "CURRENT_COMMIT": current[0],
        }
    sys.exit("no earlier deployment of another release can be rolled back to (RB-25)")


def rollback(app: dict[str, Any], deployment_id: str) -> str:
    """App Platform's rollback, which "restores the app's code, configuration, and app spec,
    but does not affect database data" (DigitalOcean). It creates a new deployment (phase
    PENDING_BUILD first); ``wait`` follows it to ACTIVE. ``skip_pin``: committed at once, so
    the next promotion is not blocked. The image is the digest the earlier deployment ran,
    verified when it was promoted; the rollback does not verify it again."""
    before = (deployments(app["id"])[:1] or [{}])[0].get("id")
    call(
        "POST",
        f"/apps/{app['id']}/rollback",
        {"deployment_id": deployment_id, "skip_pin": True},
    )
    print("rollback started")
    return str(before or "")


def failed_steps(deployment: dict[str, Any]) -> list[str]:
    """App Platform's own names and reasons for the steps that did not succeed."""
    lines: list[str] = []

    def walk(steps: list[dict[str, Any]]) -> None:
        for step in steps:
            if step.get("status") != "SUCCESS":
                reason = step.get("reason") or {}
                lines.append(
                    f"{step.get('name')}: {step.get('status')} "
                    f"{reason.get('code') or ''} {reason.get('message') or ''}".rstrip()
                )
            walk(step.get("steps") or [])

    walk((deployment.get("progress") or {}).get("steps") or [])
    return lines


def explain(app_id: str, before: str | None, out_dir: Path) -> None:
    """Why the newest deployment failed: its failed steps, and its deploy and run logs saved
    to ``out_dir`` for scripts/app-log-summary.sh (the Actions log is public: never print
    them raw, test_ci_logs.py)."""
    latest = (deployments(app_id)[:1] or [{}])[0]
    if not latest.get("id") or latest["id"] == before:
        print("no new deployment started")
        return
    for line in failed_steps(latest):
        print(line)
    for kind in ("DEPLOY", "RUN"):
        path = f"/apps/{app_id}/deployments/{latest['id']}/logs?type={kind}&follow=false"
        urls = call("GET", path).get("historic_urls") or []
        if urls:
            with urllib.request.urlopen(urls[0], timeout=60) as res:  # noqa: S310 - DO's https URL
                (out_dir / f"production-{kind.lower()}.txt").write_bytes(res.read())


def emit(outputs: dict[str, str]) -> None:
    """Hand values to the next workflow step ($GITHUB_ENV), or print them locally."""
    env_file = os.environ.get("GITHUB_ENV")
    if not env_file:
        for k, v in outputs.items():
            print(f"{k}={v}")
        return
    with open(env_file, "a") as fh:
        for k, v in outputs.items():
            fh.write(f"{k}={v}\n")


def deploy_app(branch: str = "main") -> None:
    cluster = ensure_database(wait=True)
    existing = find_app()
    values = app_secrets(cluster)
    if existing:
        # Keep the existing data key: replacing it would make stored External IDs unreadable.
        for svc in existing["spec"].get("services", []) + existing["spec"].get("workers", []):
            for env in svc.get("envs", []):
                if env["key"] == "CLOUDOPTICS_LOCAL_DATA_KEY" and env.get("value"):
                    values["LOCAL_DATA_KEY"] = env["value"]  # encrypted value, passed back as-is
    if ENV.pinned_release:
        commit, digest = release_from_env()
        branch = RELEASE_BRANCH_PREFIX + commit
        values |= {"PUBLIC_HOST": public_host(), "RELEASE_DIGEST": digest, "RELEASE_BRANCH": branch}
    spec = render_spec(values)
    left = sorted(set(PLACEHOLDER.findall(json.dumps(spec))))
    if left:
        sys.exit(f"the app spec still has placeholders: {', '.join(left)}")
    live = existing["spec"] if existing else None
    reported = apply_runtime_config(spec, live)  # named there: moved, or a switch taken off
    # Made after the kept values are back, so a kept setting is never named. Names only.
    removed = [s for s in settings_dropped(spec, live) if s not in reported]
    reverted = settings_reverted(spec, live)
    if removed:
        # Not carried by the spec or RUNTIME_PLAIN / RUNTIME_SECRET (or an app-level value only
        # builds saw): give it a route (a GitHub secret or variable, or the spec) instead of
        # typing it in the console again.
        warn(f"settings removed from the app (not carried): {', '.join(removed)}")
    if reverted:
        # The spec sets these: change them in app.yaml by PR, never in the console.
        warn(
            "settings put back to the app spec's value (changed in the console): "
            f"{', '.join(reverted)}"
        )
    for site in spec.get("static_sites", []):
        site["git"]["branch"] = branch  # main normally; a feature branch for a trial deploy
    proposal: dict[str, Any] = {"spec": spec}
    if existing:
        proposal["app_id"] = existing["id"]  # lets already-encrypted secrets validate
    call("POST", "/apps/propose", proposal)  # validates the spec
    before = None
    if existing:
        if ENV.pinned_release:
            mask(str(existing["id"]))
            before = (deployments(existing["id"])[:1] or [{}])[0].get("id")
        app = call("PUT", f"/apps/{existing['id']}", {"spec": spec})["app"]
        print(f"updated app {APP_NAME} ({app['id']})")
    else:
        app = call("POST", "/apps", {"spec": spec, "project_id": ensure_project()})["app"]
        if ENV.pinned_release:
            mask(str(app["id"]))
        print(f"created app {APP_NAME} ({app['id']})")
    # Only the app may reach the database once it exists.
    call(
        "PUT",
        f"/databases/{cluster['id']}/firewall",
        {"rules": [{"type": "app", "value": app["id"]}]},
    )
    print("database firewall: only the app may connect")
    if ENV.pinned_release:
        # The workflow waits for this deployment and smoke-tests the app's own address.
        emit({"APP_ID": str(app["id"]), "PREVIOUS_DEPLOYMENT": before or ""})
    configure_alerting(str(app["id"]))


# DigitalOcean Uptime probes from these regions (us_east, us_west, eu_west, se_asia are the
# choices; there is no African probe). One check is free per month, then $1 a check.
UPTIME_REGIONS = ["eu_west", "us_east"]


def uptime_checks(app_url: str) -> dict[str, dict[str, Any]]:
    return {
        f"{APP_NAME} api readyz": {
            "target": f"{app_url}/api/readyz",
            "alerts": [
                {"name": "api down", "type": "down", "period": "2m"},
                {
                    "name": "api slow",
                    "type": "latency",
                    "threshold": 2000,
                    "comparison": "greater_than",
                    "period": "10m",
                },
            ],
        },
        # "/" is the public site since SITE-13 (the app is at /app); the name is kept so the
        # existing check is updated rather than a second one created.
        f"{APP_NAME} web": {
            "target": f"{app_url}/",
            "alerts": [
                {"name": "web down", "type": "down", "period": "2m"},
                {
                    "name": "certificate expiring",
                    "type": "ssl_expiry",
                    "threshold": 14,
                    "comparison": "less_than",
                    "period": "1h",
                },
            ],
        },
    }


def alert_emails() -> list[str]:
    raw = os.environ.get("ALERT_EMAILS", "")
    return [e.strip() for e in raw.split(",") if e.strip()]


def assign_alert_destinations(app_id: str, emails: list[str]) -> int:
    """Send every app and component alert rule to ``emails``; Slack webhooks are kept."""
    alerts = call("GET", f"/apps/{app_id}/alerts").get("alerts") or []
    for alert in alerts:
        call(
            "POST",
            f"/apps/{app_id}/alerts/{alert['id']}/destinations",
            {"emails": emails, "slack_webhooks": alert.get("slack_webhooks") or []},
        )
    return len(alerts)


def ensure_uptime_checks(emails: list[str], app_url: str) -> int:
    """Create or update the uptime checks and their alerts, found by name (idempotent)."""
    wanted_checks = uptime_checks(app_url)
    existing = {
        c["name"]: c for c in call("GET", "/uptime/checks?per_page=200").get("checks") or []
    }
    for name, want in wanted_checks.items():
        body = {
            "name": name,
            "type": "https",
            "target": want["target"],
            "regions": UPTIME_REGIONS,
            "enabled": True,
        }
        if name in existing:
            check_id = existing[name]["id"]
            call("PUT", f"/uptime/checks/{check_id}", body)
        else:
            check_id = call("POST", "/uptime/checks", body)["check"]["id"]
            print(f"created uptime check {name}")
        current = {
            a["name"]: a
            for a in call("GET", f"/uptime/checks/{check_id}/alerts").get("alerts") or []
        }
        for alert in want["alerts"]:
            payload = {**alert, "notifications": {"email": emails, "slack": []}}
            if alert["name"] in current:
                alert_id = current[alert["name"]]["id"]
                call("PUT", f"/uptime/checks/{check_id}/alerts/{alert_id}", payload)
            else:
                call("POST", f"/uptime/checks/{check_id}/alerts", payload)
    return len(wanted_checks)


def serves_this_app(app_url: str) -> bool:
    """Production's host answers for an app before uptime checks watch it: until the DNS
    record points at production (RB-25), the checks would only report it down."""
    try:
        with urllib.request.urlopen(f"{app_url}/api/healthz", timeout=20) as res:  # noqa: S310 - https host from PUBLIC_HOST
            return bool(res.status == 200)
    except (OSError, ValueError):
        return False


def configure_alerting(app_id: str) -> None:
    emails = alert_emails()
    if not emails:
        print("ALERT_EMAILS not set: alert recipients unchanged, uptime checks not managed")
        return
    count = assign_alert_destinations(app_id, emails)
    app_url = public_url()
    if ENV.pinned_release and not serves_this_app(app_url):
        print(f"alerting: {count} alert rules notify {len(emails)} address(es); uptime checks")
        print("wait until the public host answers (DNS, RB-25); a later run creates them")
        return
    checks = ensure_uptime_checks(emails, app_url)
    print(
        f"alerting: {count} alert rules and {checks} uptime checks notify {len(emails)} address(es)"
    )


def status() -> None:
    cluster = find_cluster()
    print("database:", cluster and {k: cluster[k] for k in ("name", "status", "region", "size")})
    app = find_app()
    if app:
        print(
            "app:",
            app["id"],
            app.get("live_url"),
            (app.get("active_deployment") or {}).get("phase"),
            (app.get("in_progress_deployment") or {}).get("phase"),
        )
    else:
        print("app: none")


def print_release() -> None:
    """``commit=`` and ``digest=`` of the release production runs now (empty: no app yet)."""
    if not ENV.pinned_release:
        sys.exit("release: production only (staging runs the main tag)")
    refuse_shared_team()
    app = find_app()
    release = live_release(app) if app else None
    commit, digest = release or ("", "")
    if app and not release:
        sys.exit(f"{APP_NAME} runs no pinned release (its spec has no digest and release branch)")
    print(f"commit={commit}")
    print(f"digest={digest}")


def production_app() -> dict[str, Any]:
    if not ENV.pinned_release:
        sys.exit("production only (DEPLOY_ENVIRONMENT=production)")
    refuse_shared_team()
    app = find_app()
    if app is None:
        sys.exit(f"{APP_NAME} does not exist yet (docs/11g RB-25)")
    mask(str(app["id"]))
    return app


def main(argv: list[str]) -> None:
    command = argv[1] if len(argv) > 1 else "status"
    if command == "database":
        c = ensure_database(wait="--no-wait" not in argv)
        print(f"{DB_CLUSTER}: {c['status']}")
    elif command == "app":
        if "--branch" in argv and ENV.pinned_release:
            sys.exit("--branch is for staging trial deploys; production runs RELEASE_COMMIT")
        branch = argv[argv.index("--branch") + 1] if "--branch" in argv else "main"
        deploy_app(branch)
    elif command == "release":
        print_release()
    elif command == "public-url":
        print(public_url())
    elif command == "wait":
        # After ``app`` (APP_ID, PREVIOUS_DEPLOYMENT; the release from RELEASE_COMMIT and
        # RELEASE_DIGEST) or ``rollback`` (the same two, and EXPECTED_COMMIT, EXPECTED_DIGEST).
        if os.environ.get("EXPECTED_COMMIT"):
            release = (os.environ["EXPECTED_COMMIT"], os.environ.get("EXPECTED_DIGEST") or "")
        else:
            release = release_from_env()
        wait_and_report(os.environ["APP_ID"], os.environ.get("PREVIOUS_DEPLOYMENT"), *release)
    elif command == "rollback-plan":
        app = production_app()
        chosen = argv[argv.index("--deployment") + 1] if "--deployment" in argv else None
        emit({"APP_ID": str(app["id"]), **rollback_plan(app, chosen or None)})
    elif command == "explain":
        explain(os.environ["APP_ID"], os.environ.get("PREVIOUS_DEPLOYMENT"), Path(argv[2]))
    elif command == "rollback":
        app = production_app()
        target = os.environ["TARGET_DEPLOYMENT"]
        plan = rollback_plan(app, target)  # checked again just before the call
        before = rollback(app, plan["TARGET_DEPLOYMENT"])
        emit(
            {
                "PREVIOUS_DEPLOYMENT": before,
                "EXPECTED_COMMIT": plan["TARGET_COMMIT"],
                "EXPECTED_DIGEST": plan["TARGET_DIGEST"],
            }
        )
    else:
        status()


if __name__ == "__main__":
    main(sys.argv)
