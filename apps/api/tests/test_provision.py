"""infra/digitalocean/provision.py: runtime settings are applied and never silently dropped."""

import base64
import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import typing
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import SecretStr, ValidationError

from cloudoptics.platform.settings import Settings

ROOT = Path(__file__).resolve().parents[3]
PROVISION = ROOT / "infra" / "digitalocean" / "provision.py"
spec = importlib.util.spec_from_file_location("provision", PROVISION)
assert spec and spec.loader
provision = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provision)


def app_spec() -> dict[str, Any]:
    base = [{"key": "CLOUDOPTICS_ENVIRONMENT", "value": "staging"}]
    return {
        "services": [{"name": "api", "envs": list(base)}],
        "workers": [{"name": "worker", "envs": list(base)}],
        "jobs": [{"name": "migrate", "envs": list(base)}],
    }


def envs(spec: dict[str, Any], name: str) -> dict[str, dict[str, Any]]:
    for comp in spec["services"] + spec["workers"] + spec["jobs"]:
        if comp["name"] == name:
            return {e["key"]: e for e in comp["envs"]}
    raise KeyError(name)


def test_supplied_values_reach_api_and_worker_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKOS_CLIENT_ID", "client_01")
    monkeypatch.setenv("WORKOS_API_KEY", "sk_live_x")
    monkeypatch.setenv("BROKER_AWS_ACCESS_KEY_ID", "AKIA1")
    monkeypatch.setenv("BROKER_AWS_SECRET_ACCESS_KEY", "s3cret")
    monkeypatch.setenv("CLOUDOPTICS_AWS_BROKER_ROLE_ARN", "arn:aws:iam::1:role/CloudopticsBroker")
    monkeypatch.setenv(
        "CLOUDOPTICS_CFN_BILLING_TEMPLATE_URL", "https://b.s3/cfn/v1/billing-role.yaml"
    )
    spec = app_spec()
    provision.apply_runtime_config(spec, None)
    for name in ("api", "worker"):
        e = envs(spec, name)
        assert e["CLOUDOPTICS_WORKOS_CLIENT_ID"]["value"] == "client_01"
        assert e["CLOUDOPTICS_WORKOS_API_KEY"]["type"] == "SECRET"
        assert e["AWS_SECRET_ACCESS_KEY"] == {
            "key": "AWS_SECRET_ACCESS_KEY",
            "value": "s3cret",
            "type": "SECRET",
            "scope": "RUN_TIME",
        }
        assert e["CLOUDOPTICS_CLOUDOPTICS_PRINCIPAL_ARN"]["value"].endswith("CloudopticsBroker")
        assert e["CLOUDOPTICS_CFN_QUICK_CREATE_ENABLED"]["value"] == "true"
        assert e["CLOUDOPTICS_ENVIRONMENT"]["value"] == "staging"
    assert "AWS_SECRET_ACCESS_KEY" not in envs(spec, "migrate")


def test_existing_values_survive_a_plain_redeploy(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (*provision.RUNTIME_PLAIN.values(), *provision.RUNTIME_SECRET.values()):
        monkeypatch.delenv(var, raising=False)
    current = app_spec()
    kept = {"key": "CLOUDOPTICS_WORKOS_API_KEY", "type": "SECRET", "value": "EV[1:abc]"}
    current["services"][0]["envs"].append(kept)
    spec = app_spec()
    provision.apply_runtime_config(spec, current)
    assert envs(spec, "api")["CLOUDOPTICS_WORKOS_API_KEY"] == kept
    assert "CLOUDOPTICS_WORKOS_API_KEY" not in envs(spec, "worker")


def test_a_new_value_replaces_the_old_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROKER_AWS_ACCESS_KEY_ID", "AKIA-NEW")
    current = app_spec()
    current["services"][0]["envs"].append({"key": "AWS_ACCESS_KEY_ID", "value": "AKIA-OLD"})
    spec = app_spec()
    provision.apply_runtime_config(spec, current)
    api = [e for e in spec["services"][0]["envs"] if e["key"] == "AWS_ACCESS_KEY_ID"]
    assert [e["value"] for e in api] == ["AKIA-NEW"]


def test_the_applied_spec_keeps_every_alert_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKOS_API_KEY", "sk_x")
    spec = provision.render_spec({"APP_DATABASE_URL": "u", "LOCAL_DATA_KEY": "k"})
    provision.apply_runtime_config(spec, None)
    assert {a["rule"] for a in spec["alerts"]} == {"DEPLOYMENT_FAILED", "DOMAIN_FAILED"}
    for comp in (spec["services"][0], spec["workers"][0]):
        assert {a["rule"] for a in comp["alerts"]} >= {
            "CPU_UTILIZATION",
            "MEM_UTILIZATION",
            "RESTART_COUNT",
        }
        assert all(a["operator"] == "GREATER_THAN" and a["window"] for a in comp["alerts"])


class FakeApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.checks: list[dict[str, Any]] = []
        self.alerts: dict[str, list[dict[str, Any]]] = {}

    def __call__(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        self.calls.append((method, path, body))
        if path == "/apps/app-1/alerts":
            return {"alerts": [{"id": "a1", "slack_webhooks": [{"url": "s"}]}, {"id": "a2"}]}
        if path.startswith("/uptime/checks?"):
            return {"checks": self.checks}
        if method == "POST" and path == "/uptime/checks":
            check = {"id": f"c{len(self.checks)}", "name": body["name"]}
            self.checks.append(check)
            return {"check": check}
        if path.endswith("/alerts") and path.startswith("/uptime/checks/"):
            check_id = path.split("/")[3]
            if method == "POST":
                self.alerts.setdefault(check_id, []).append({"id": body["name"], **body})
            return {"alerts": self.alerts.get(check_id, [])}
        return {}


def test_alerting_is_skipped_without_recipients(monkeypatch: pytest.MonkeyPatch) -> None:
    api = FakeApi()
    monkeypatch.setattr(provision, "call", api)
    monkeypatch.delenv("ALERT_EMAILS", raising=False)
    provision.configure_alerting("app-1")
    assert api.calls == []


def test_alerting_sets_recipients_and_uptime_checks_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = FakeApi()
    monkeypatch.setattr(provision, "call", api)
    monkeypatch.setenv("ALERT_EMAILS", "oncall@example.com, founder@example.com")
    provision.configure_alerting("app-1")
    destinations = [c for c in api.calls if c[1].endswith("/destinations")]
    assert [c[1] for c in destinations] == [
        "/apps/app-1/alerts/a1/destinations",
        "/apps/app-1/alerts/a2/destinations",
    ]
    assert destinations[0][2] == {
        "emails": ["oncall@example.com", "founder@example.com"],
        "slack_webhooks": [{"url": "s"}],
    }
    targets = {c[2]["target"] for c in api.calls if c[:2] == ("POST", "/uptime/checks")}
    assert targets == {
        "https://cloudoptics.cloudboosta.com/api/readyz",
        "https://cloudoptics.cloudboosta.com/",
    }
    created_alerts = sum(len(v) for v in api.alerts.values())
    assert created_alerts == 4

    api.calls.clear()
    provision.configure_alerting("app-1")  # a second run updates, never duplicates
    assert not [c for c in api.calls if c[0] == "POST" and "/uptime/" in c[1]]
    assert sum(len(v) for v in api.alerts.values()) == 4


def test_roles_anywhere_and_kms_settings_reach_api_and_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLOUDOPTICS_BROKER_CREDENTIALS", "roles_anywhere")
    monkeypatch.setenv("CLOUDOPTICS_ROLES_ANYWHERE_CERTIFICATE", "Q0VSVA==")
    monkeypatch.setenv("CLOUDOPTICS_ROLES_ANYWHERE_PRIVATE_KEY", "S0VZ")
    monkeypatch.setenv("CLOUDOPTICS_KMS_KEY_ID", "arn:aws:kms:eu-west-2:1:key/k")
    monkeypatch.setenv("CLOUDOPTICS_KMS_REQUIRED", "false")
    spec = app_spec()
    provision.apply_runtime_config(spec, None)
    for name in ("api", "worker"):
        e = envs(spec, name)
        assert e["CLOUDOPTICS_ROLES_ANYWHERE_PRIVATE_KEY"]["type"] == "SECRET"
        assert "type" not in e["CLOUDOPTICS_ROLES_ANYWHERE_CERTIFICATE"]
        assert e["CLOUDOPTICS_BROKER_CREDENTIALS"]["value"] == "roles_anywhere"
        assert e["CLOUDOPTICS_KMS_KEY_ID"]["value"].endswith("key/k")
    assert "CLOUDOPTICS_ROLES_ANYWHERE_PRIVATE_KEY" not in envs(spec, "migrate")


def test_the_deleted_broker_users_key_is_taken_off_the_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (*provision.RUNTIME_PLAIN.values(), *provision.RUNTIME_SECRET.values()):
        monkeypatch.delenv(var, raising=False)
    current = app_spec()
    for comp in current["services"] + current["workers"]:
        comp["envs"] += [
            {"key": "AWS_ACCESS_KEY_ID", "type": "SECRET", "value": "EV[1:a]"},
            {"key": "AWS_SECRET_ACCESS_KEY", "type": "SECRET", "value": "EV[1:b]"},
        ]
    spec = app_spec()
    provision.apply_runtime_config(spec, current)
    assert "AWS_ACCESS_KEY_ID" in envs(spec, "api")  # kept on a plain redeploy
    monkeypatch.setenv("BROKER_USER_DELETED", "true")
    spec = app_spec()
    provision.apply_runtime_config(spec, current)
    for name in ("api", "worker"):
        assert not {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"} & set(envs(spec, name))


def test_digitalocean_oauth_client_is_plain_and_its_secret_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-021: the "Connect DigitalOcean" OAuth app's client ID and secret."""
    for var in (*provision.RUNTIME_PLAIN.values(), *provision.RUNTIME_SECRET.values()):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLOUDOPTICS_DO_OAUTH_CLIENT_ID", "do-client")
    monkeypatch.setenv("CLOUDOPTICS_DO_OAUTH_CLIENT_SECRET", "do-secret")
    spec = app_spec()
    provision.apply_runtime_config(spec, None)
    for name in ("api", "worker"):
        e = envs(spec, name)
        assert e["CLOUDOPTICS_DO_OAUTH_CLIENT_ID"]["value"] == "do-client"
        assert "type" not in e["CLOUDOPTICS_DO_OAUTH_CLIENT_ID"]
        assert e["CLOUDOPTICS_DO_OAUTH_CLIENT_SECRET"]["type"] == "SECRET"
    assert "CLOUDOPTICS_DO_OAUTH_CLIENT_SECRET" not in envs(spec, "migrate")


def test_gcp_settings_reach_api_and_worker_as_plain_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-019: the two values infra/gcp/setup.sh prints, set by Staging setup."""
    for var in (*provision.RUNTIME_PLAIN.values(), *provision.RUNTIME_SECRET.values()):
        monkeypatch.delenv(var, raising=False)
    provider = "projects/1/locations/global/workloadIdentityPools/cloudoptics/providers/aws-broker"
    monkeypatch.setenv("CLOUDOPTICS_GCP_WORKLOAD_PROVIDER", provider)
    monkeypatch.setenv("CLOUDOPTICS_GCP_SERVICE_ACCOUNT_PROJECT", "cloudoptics-staging")
    spec = app_spec()
    provision.apply_runtime_config(spec, None)
    for name in ("api", "worker"):
        e = envs(spec, name)
        assert e["CLOUDOPTICS_GCP_WORKLOAD_PROVIDER"]["value"] == provider
        assert e["CLOUDOPTICS_GCP_SERVICE_ACCOUNT_PROJECT"]["value"] == "cloudoptics-staging"
        assert "type" not in e["CLOUDOPTICS_GCP_WORKLOAD_PROVIDER"]


# --- SETTINGS-CARRY: every setting a deployed app needs comes from GitHub, and survives ------
#
# App Platform keeps the values set in its console in the app spec, and provision.py sends the
# whole spec on every Staging setup and Production setup run: a setting neither the spec nor
# RUNTIME_PLAIN / RUNTIME_SECRET name was removed by the next run (found 30 Dec 2026: ADR-033
# told the owner to put the Atlassian app's credentials on the app that way).

#: Feature switches each environment turns on by itself: a GitHub variable (production's
#: PRODUCTION_ + the name) set to true or false, then that environment's setup run.
SWITCHES = {
    "CLOUDOPTICS_JIRA_ISSUES": "JIRA_ISSUES",
    "CLOUDOPTICS_COSTMAP_MOVES": "COSTMAP_MOVES",
    "CLOUDOPTICS_DATA_LOCATION": "DATA_LOCATION",
    "CLOUDOPTICS_FX_STALE_ALERTS": "FX_STALE_ALERTS",
    "CLOUDOPTICS_MAPPING_RELOAD_ENABLED": "MAPPING_RELOAD_ENABLED",
    "CLOUDOPTICS_NARRATIVE_ENABLED": "NARRATIVE_ENABLED",
    "CLOUDOPTICS_WEEKLY_REVIEW": "WEEKLY_REVIEW",  # ADR-038 §1
    "CLOUDOPTICS_SPIKE_WARNING": "SPIKE_WARNING",  # ADR-039 (4b-ALR)
    "CLOUDOPTICS_BILLING_ENABLED": "BILLING_ENABLED",  # ADR-032 §11 (PR #228)
}
#: Billing (ADR-032 §10, PR #228 review round 7): app setting -> (the GitHub name in staging, a
#: secret). The vendors' keys and webhook secrets are secrets (the Paystack signing secret is
#: optional, ADR-032 §5); the catalogue (price ids and plan codes, public) and the partners'
#: end date are variables; the design partners are workspace ids, read from a secret only.
BILLING = {
    "CLOUDOPTICS_BILLING_STRIPE_SECRET_KEY": ("BILLING_STRIPE_SECRET_KEY", True),
    "CLOUDOPTICS_BILLING_STRIPE_WEBHOOK_SECRET": ("BILLING_STRIPE_WEBHOOK_SECRET", True),
    "CLOUDOPTICS_BILLING_PAYSTACK_SECRET_KEY": ("BILLING_PAYSTACK_SECRET_KEY", True),
    "CLOUDOPTICS_BILLING_PAYSTACK_WEBHOOK_SECRET": ("BILLING_PAYSTACK_WEBHOOK_SECRET", True),
    "CLOUDOPTICS_BILLING_CATALOGUE_JSON": ("BILLING_CATALOGUE_JSON", False),
    "CLOUDOPTICS_BILLING_DESIGN_PARTNERS": ("BILLING_DESIGN_PARTNERS", False),
    "CLOUDOPTICS_BILLING_DESIGN_PARTNER_UNTIL": ("BILLING_DESIGN_PARTNER_UNTIL", False),
    "CLOUDOPTICS_BILLING_ENABLED": ("BILLING_ENABLED", False),
}
#: Carried since SETTINGS-CARRY: app setting -> (the GitHub name in staging, a secret).
CARRIED = {
    "CLOUDOPTICS_JIRA_CLIENT_ID": ("JIRA_CLIENT_ID", False),
    "CLOUDOPTICS_JIRA_CLIENT_SECRET": ("JIRA_CLIENT_SECRET", True),
    "CLOUDOPTICS_FX_RATE_OWNER_EMAILS": ("FX_RATE_OWNER_EMAILS", True),
    # Not ANTHROPIC_API_KEY: the Claude GitHub App's setup asks for a repository secret of that
    # name (CI's own key), which Staging setup would read whenever its environment had none.
    "CLOUDOPTICS_ANTHROPIC_API_KEY": ("CLOUDOPTICS_ANTHROPIC_API_KEY", True),
    # ADR-010: a keyed feed puts its key in the URL (ExchangeRate-API's /v6/<key>/latest/USD).
    "CLOUDOPTICS_FX_FEED_URL": ("FX_FEED_URL", True),
    "CLOUDOPTICS_MAP_GATE_EXCLUDED_WORKSPACES": ("MAP_GATE_EXCLUDED_WORKSPACES", False),
    "CLOUDOPTICS_COSTMAP_DEPLOY_WORKSPACES": ("COSTMAP_DEPLOY_WORKSPACES", False),
    "CLOUDOPTICS_COSTMAP_MOVES_WORKSPACES": ("COSTMAP_MOVES_WORKSPACES", False),
    "CLOUDOPTICS_COSTMAP_ROUNDTRIP_WORKSPACE": ("COSTMAP_ROUNDTRIP_WORKSPACE", False),
    **{key: (source, False) for key, source in SWITCHES.items()},
    **BILLING,
}
#: Plain on the app, but read only from GitHub *secrets*: GitHub prints every step's `env` in
#: this public repository's log and masks secrets only. Production's lists name pilot
#: customers' workspaces.
GITHUB_SECRET_ONLY = {
    "CLOUDOPTICS_MAP_GATE_EXCLUDED_WORKSPACES",
    "CLOUDOPTICS_COSTMAP_DEPLOY_WORKSPACES",
    "CLOUDOPTICS_COSTMAP_MOVES_WORKSPACES",
    "CLOUDOPTICS_COSTMAP_ROUNDTRIP_WORKSPACE",
    "CLOUDOPTICS_BILLING_DESIGN_PARTNERS",  # workspace ids of pilot customers
}
#: The placeholders provision.py fills from the environment's own database cluster.
FROM_CLUSTER = {
    "APP_DATABASE_URL": "EV[1:app-db]",
    "OWNER_DATABASE_URL": "EV[1:owner-db]",
    "LOCAL_DATA_KEY": "EV[1:data-key]",
}


def every_source() -> set[str]:
    return {*provision.RUNTIME_PLAIN.values(), *provision.RUNTIME_SECRET.values()} | {
        source for source, _ in CARRIED.values()
    }


def clear_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run that supplies nothing (no stray value from the machine running the tests)."""
    for var in (*every_source(), "BROKER_USER_DELETED", "GITHUB_ACTIONS"):
        monkeypatch.delenv(var, raising=False)


def staging_spec() -> dict[str, Any]:
    """The spec a Staging setup run builds, before the runtime settings are applied."""
    return provision.render_spec(FROM_CLUSTER)


def live_app_with(extra: list[dict[str, Any]]) -> dict[str, Any]:
    """The live app's spec as App Platform returns it, with ``extra`` set in the console on
    the API and the worker."""
    live = staging_spec()
    for comp in live["services"] + live["workers"]:
        comp["envs"] += copy.deepcopy(extra)
    return live


def test_a_jira_secret_set_on_the_app_survives_the_next_setup_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The defect: ADR-033 §8's owner step put the Atlassian app's secret on the app, and the
    next Staging setup run (which supplies no Jira value) dropped it."""
    clear_sources(monkeypatch)
    console = {
        "key": "CLOUDOPTICS_JIRA_CLIENT_SECRET",
        "type": "SECRET",
        "value": "EV[1:jira]",
        "scope": "RUN_TIME",
    }
    spec = staging_spec()
    provision.apply_runtime_config(spec, live_app_with([console]))
    for name in ("api", "worker"):
        assert envs(spec, name).get("CLOUDOPTICS_JIRA_CLIENT_SECRET") == console, name


def route(key: str) -> tuple[str, bool]:
    """(the environment variable provision.py reads, a secret) for an app setting."""
    if key in provision.RUNTIME_SECRET:
        assert key not in provision.RUNTIME_PLAIN, f"{key} is in both maps"
        return provision.RUNTIME_SECRET[key], True
    assert key in provision.RUNTIME_PLAIN, f"{key}: provision.py does not carry it"
    return provision.RUNTIME_PLAIN[key], False


@pytest.mark.parametrize(
    "key", sorted({*provision.RUNTIME_PLAIN, *provision.RUNTIME_SECRET, *CARRIED})
)
def test_each_carried_setting_reaches_api_and_worker_and_is_kept_when_not_supplied(
    key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_sources(monkeypatch)
    source, secret = route(key)
    if key in CARRIED:
        assert (source, secret) == CARRIED[key]
    value = "true" if key in SWITCHES else "value-1"
    monkeypatch.setenv(source, value)
    supplied = staging_spec()
    provision.apply_runtime_config(supplied, None)
    for name in ("api", "worker"):
        env = envs(supplied, name)[key]
        expected = {"key": key, "value": value, "scope": "RUN_TIME"}
        assert env == ({**expected, "type": "SECRET"} if secret else expected), name
    assert key not in envs(supplied, "migrate")
    # The next run supplies nothing: the value already on the app is kept (App Platform
    # returns a secret encrypted, and takes it back as it is).
    monkeypatch.delenv(source)
    live = copy.deepcopy(supplied)
    for comp in live["services"] + live["workers"]:
        for env in comp["envs"]:
            if env["key"] == key and secret:
                env["value"] = "EV[1:value-1]"
    again = staging_spec()
    provision.apply_runtime_config(again, live)
    for name in ("api", "worker"):
        assert envs(again, name)[key] == envs(live, name)[key], name


def test_the_run_names_every_setting_it_removes_from_the_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A value typed in the console that nothing carries is still removed (the spec and
    GitHub are the source of the settings), and the run's log says which: names only."""
    clear_sources(monkeypatch)
    typed = {"key": "CLOUDOPTICS_TYPED_IN_CONSOLE", "value": "s3cret-value"}
    live = live_app_with([typed])
    live["envs"] = [{"key": "APP_LEVEL_SETTING", "value": "x"}]
    live["jobs"][0]["envs"].append({"key": "TYPED_ON_MIGRATE", "value": "y"})
    live["static_sites"][0]["envs"].append({"key": "TYPED_ON_SITE", "value": "z"})
    assert [c["name"] for c in (live["jobs"][0], live["static_sites"][0])] == ["migrate", "site"]
    spec = staging_spec()
    provision.apply_runtime_config(spec, live)
    assert provision.settings_dropped(spec, live) == [
        "(app):APP_LEVEL_SETTING",
        "api:CLOUDOPTICS_TYPED_IN_CONSOLE",
        "migrate:TYPED_ON_MIGRATE",
        "site:TYPED_ON_SITE",
        "worker:CLOUDOPTICS_TYPED_IN_CONSOLE",
    ]
    assert provision.settings_dropped(spec, None) == []
    assert provision.settings_dropped(spec, copy.deepcopy(spec)) == []


def test_a_carried_setting_typed_at_the_app_level_moves_to_api_and_worker(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """App-Level Environment Variables reach every component and the static sites' builds
    (DigitalOcean). A carried name typed there is moved onto the API and the worker, with its
    type (a secret stays a secret) and scope RUN_TIME, and the app-level copy is dropped. A
    component's own value wins, as on App Platform. The log names it, never its value."""
    clear_sources(monkeypatch)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    live = staging_spec()
    live["envs"] = [
        {
            "key": "CLOUDOPTICS_JIRA_CLIENT_SECRET",
            "type": "SECRET",
            "value": "EV[1:jira-at-app-level]",
            "scope": "RUN_AND_BUILD_TIME",
        },
        {"key": "CLOUDOPTICS_JIRA_CLIENT_ID", "value": "client-at-app-level"},
    ]
    own = {"key": "CLOUDOPTICS_JIRA_CLIENT_ID", "value": "client-on-api", "scope": "RUN_TIME"}
    live["services"][0]["envs"].append(own)
    spec = staging_spec()
    reported = provision.apply_runtime_config(spec, live)
    assert reported == ["(app):CLOUDOPTICS_JIRA_CLIENT_ID", "(app):CLOUDOPTICS_JIRA_CLIENT_SECRET"]
    for name in ("api", "worker"):
        assert envs(spec, name)["CLOUDOPTICS_JIRA_CLIENT_SECRET"] == {
            "key": "CLOUDOPTICS_JIRA_CLIENT_SECRET",
            "type": "SECRET",
            "value": "EV[1:jira-at-app-level]",
            "scope": "RUN_TIME",
        }, name
    assert envs(spec, "api")["CLOUDOPTICS_JIRA_CLIENT_ID"] == own
    assert envs(spec, "worker")["CLOUDOPTICS_JIRA_CLIENT_ID"] == {
        "key": "CLOUDOPTICS_JIRA_CLIENT_ID",
        "value": "client-at-app-level",
        "scope": "RUN_TIME",
    }
    assert "CLOUDOPTICS_JIRA_CLIENT_SECRET" not in envs(spec, "migrate")
    assert not spec.get("envs")  # no app-level copy: the static sites' builds never see it
    # The removal report (app level) still lists what left the app's level; deploy_app names
    # these as moved, not as lost.
    assert {"(app):CLOUDOPTICS_JIRA_CLIENT_ID", "(app):CLOUDOPTICS_JIRA_CLIENT_SECRET"} <= set(
        provision.settings_dropped(spec, live)
    )
    out = capsys.readouterr().out
    assert "CLOUDOPTICS_JIRA_CLIENT_SECRET" in out
    for value in ("EV[1:jira-at-app-level]", "client-at-app-level", "client-on-api"):
        assert value not in out
    # A value from GitHub replaces the app-level one.
    monkeypatch.setenv("JIRA_CLIENT_SECRET", "from-github")
    spec = staging_spec()
    provision.apply_runtime_config(spec, live)
    assert envs(spec, "worker")["CLOUDOPTICS_JIRA_CLIENT_SECRET"]["value"] == "from-github"


# Settings whose names say they hold a secret or addresses, or differ per environment.
SECRET_NAME = re.compile(r"_(key|secret|token|password|emails)$")
#: URLs that carry a credential: the database passwords, and a keyed exchange-rate feed's key
#: (ExchangeRate-API: GET https://v6.exchangerate-api.com/v6/YOUR-API-KEY/latest/USD).
CREDENTIAL_URLS = {"database_url", "app_database_url", "fx_feed_url"}
PER_ENVIRONMENT_NAME = re.compile(r"_(client_id|workspace|workspaces)$")
#: Never given to a deployed environment, and why.
LOCAL_ONLY = {
    "dev_auth_secret": "signs local tokens; auth_mode=dev is refused in staging and production",
}


def is_secret(name: str) -> bool:
    annotation = Settings.model_fields[name].annotation
    return (
        annotation is SecretStr
        or SecretStr in typing.get_args(annotation)
        or bool(SECRET_NAME.search(name))
        or name in CREDENTIAL_URLS
    )


def spec_secrets() -> set[str]:
    """The settings both specs fill with SECRET placeholders (the database cluster's values)."""
    spec = yaml.safe_load(provision.SPEC.read_text(encoding="utf-8"))
    return {
        e["key"]
        for kind in ("services", "workers", "jobs")
        for comp in spec[kind]
        for e in comp.get("envs", [])
        if e.get("type") == "SECRET"
    }


def test_every_secret_setting_reaches_deployed_apps_as_a_secret() -> None:
    """Each SecretStr, key, token, secret or address list of Settings is carried from GitHub
    as an encrypted App Platform value, filled from the cluster, or local only (with why)."""
    found = sorted(n for n in Settings.model_fields if is_secret(n))
    assert {"jira_client_secret", "anthropic_api_key", "fx_rate_owner_emails"} <= set(found)
    assert set(found) >= CREDENTIAL_URLS
    for name in found:
        key = f"CLOUDOPTICS_{name.upper()}"
        if name in LOCAL_ONLY:
            assert key not in {**provision.RUNTIME_PLAIN, **provision.RUNTIME_SECRET}, name
            continue
        assert key not in provision.RUNTIME_PLAIN, f"{key} would be a plain, visible value"
        assert key in provision.RUNTIME_SECRET or key in spec_secrets(), (
            f"{key} reaches no deployed app: add it to RUNTIME_SECRET and to both setup "
            "workflows, or to LOCAL_ONLY with the reason"
        )
    assert set(LOCAL_ONLY) <= set(found)


def test_every_per_environment_id_is_carried() -> None:
    """Client IDs and workspace ids differ between staging and production, so they cannot be
    in the specs (ADR-036 keeps the two equal): each comes from the environment's GitHub."""
    found = sorted(n for n in Settings.model_fields if PER_ENVIRONMENT_NAME.search(n))
    assert len(found) >= 8
    for name in found:
        assert f"CLOUDOPTICS_{name.upper()}" in provision.RUNTIME_PLAIN, name


# --- the setup workflows hand provision.py every carried setting ---------------------------

WORKFLOWS = ROOT / ".github" / "workflows"
#: Values a script of the same job writes to GITHUB_ENV before provision.py runs.
SCRIPT_OUTPUTS = {
    "infra/aws/bootstrap.py": {
        "CLOUDOPTICS_AWS_BROKER_ROLE_ARN",
        "CLOUDOPTICS_BROKER_CREDENTIALS",
        "BROKER_AWS_ACCESS_KEY_ID",
        "BROKER_AWS_SECRET_ACCESS_KEY",
        "CLOUDOPTICS_ROLES_ANYWHERE_TRUST_ANCHOR_ARN",
        "CLOUDOPTICS_ROLES_ANYWHERE_PROFILE_ARN",
        "CLOUDOPTICS_ROLES_ANYWHERE_ROLE_ARN",
        "CLOUDOPTICS_ROLES_ANYWHERE_CERTIFICATE",
        "CLOUDOPTICS_ROLES_ANYWHERE_PRIVATE_KEY",
        "CLOUDOPTICS_CFN_BILLING_TEMPLATE_URL",
        "CLOUDOPTICS_CFN_RESOURCE_TEMPLATE_URL",
        "CLOUDOPTICS_KMS_KEY_ID",
        "CLOUDOPTICS_KMS_REQUIRED",
    },
    "infra/azure/entra_certificate.py": {
        "CLOUDOPTICS_AZURE_CLIENT_ID",
        "CLOUDOPTICS_AZURE_CERTIFICATE",
        "CLOUDOPTICS_AZURE_PRIVATE_KEY",
    },
}
_PHASE_7 = "other clouds reach production with PRD Phase 7 (AWS only until the pilot works)"
#: Carried on staging only, and why.
STAGING_ONLY = {
    "CLOUDOPTICS_DO_OAUTH_CLIENT_ID": _PHASE_7,
    "CLOUDOPTICS_DO_OAUTH_CLIENT_SECRET": _PHASE_7,
    "CLOUDOPTICS_GCP_WORKLOAD_PROVIDER": _PHASE_7,
    "CLOUDOPTICS_GCP_SERVICE_ACCOUNT_PROJECT": _PHASE_7,
    "CLOUDOPTICS_AZURE_CLIENT_ID": f"{_PHASE_7}; Staging setup's Azure step makes them",
    "CLOUDOPTICS_AZURE_CERTIFICATE": f"{_PHASE_7}; Staging setup's Azure step makes them",
    "CLOUDOPTICS_AZURE_PRIVATE_KEY": f"{_PHASE_7}; Staging setup's Azure step makes them",
}
#: The workflow and job that run provision.py with each environment's values, and the
#: prefix of that environment's GitHub names (ADR-036: production's all start PRODUCTION_).
SETUP = {
    "staging": ("staging-setup.yml", "setup", ""),
    "production": ("production-setup.yml", "setup", "PRODUCTION_"),
}
READ = re.compile(r"\b(secrets|vars)\.([A-Za-z_][A-Za-z0-9_]*)")


def github_name(source: str, prefix: str) -> str:
    """The GitHub name an environment keeps a source under: staging the source itself,
    production PRODUCTION_ + the source without CLOUDOPTICS_ (the prefix already says whose)."""
    return prefix + source.removeprefix("CLOUDOPTICS_") if prefix else source


def test_billing_settings_have_a_route_named_in_the_runbook_and_the_owner_actions() -> None:
    """PR #228 review round 7 (after SETTINGS-CARRY): each billing setting reaches the API and
    the worker from its environment's GitHub (a secret where it is one), the design partners'
    list is masked item by item, and RB-18's table and ADR-032's owner actions name the exact
    GitHub names of both environments (staging `github-pages`, production `production`)."""
    billing = {n for n in Settings.model_fields if n.startswith("billing_")}
    routed = {field_of(key) for key in provision.MANAGED}
    left = {
        "billing_webhook_check_ip",  # SPEC_SWITCHES
        "billing_stripe_webhook_ips",  # public address lists: the code's defaults
        "billing_paystack_webhook_ips",
        "billing_past_due_grace_days",  # D5 tuning, the same everywhere: the code's default
    }
    assert billing - routed == left
    for key, (source, secret) in BILLING.items():
        assert {**provision.RUNTIME_PLAIN, **provision.RUNTIME_SECRET}[key] == source, key
        assert (key in provision.RUNTIME_SECRET) is secret, key
    assert "BILLING_DESIGN_PARTNERS" in provision.LIST_SOURCES
    runbook = (ROOT / "docs" / "11g_runbooks_and_operational_readiness.md").read_text("utf-8")
    rb18 = runbook.split("### RB-18:", 1)[1].split("\n### ", 1)[0]
    adr = (ROOT / "docs" / "adr" / "032-plans-and-billing.md").read_text(encoding="utf-8")
    owner = adr.split("## Owner actions", 1)[1].split("\n## ", 1)[0]
    for source, _ in BILLING.values():
        assert f"`{source}`" in rb18, source
        for prefix in ("", "PRODUCTION_"):
            assert f"`{github_name(source, prefix)}`" in owner, (prefix, source)
    assert "`github-pages`" in owner and "`production`" in owner


def test_the_script_outputs_are_what_the_scripts_write() -> None:
    for script, outputs in SCRIPT_OUTPUTS.items():
        text = (ROOT / script).read_text(encoding="utf-8")
        for name in outputs:
            assert f'"{name}"' in text, (script, name)


@pytest.mark.parametrize("environment", sorted(SETUP))
def test_each_setup_workflow_gives_provision_every_carried_setting(environment: str) -> None:
    """Each source provision.py reads is in the `provision.py app` step's environment, read
    from that environment's own GitHub name; a secret only from `secrets` (GitHub masks
    secrets in this public repository's logs, not variables). Values a script writes to
    GITHUB_ENV come from a step that runs before."""
    workflow_name, job_name, prefix = SETUP[environment]
    job = yaml.safe_load((WORKFLOWS / workflow_name).read_text(encoding="utf-8"))["jobs"][job_name]
    (apply,) = [s for s in job["steps"] if "provision.py app" in str(s.get("run", ""))]
    before = " ".join(str(s.get("run", "")) for s in job["steps"][: job["steps"].index(apply)])
    given = {**(job.get("env") or {}), **(apply.get("env") or {})}
    carried = {**provision.RUNTIME_PLAIN, **provision.RUNTIME_SECRET}
    assert set(CARRIED) <= set(carried)
    for key, source in sorted(carried.items()):
        if environment == "production" and key in STAGING_ONLY:
            assert source not in given, (key, STAGING_ONLY[key])
            continue
        scripts = [script for script, outputs in SCRIPT_OUTPUTS.items() if source in outputs]
        if scripts:
            assert scripts[0] in before, (workflow_name, key, scripts[0])
            continue
        assert source in given, f"{workflow_name}: {source} (for {key}) never reaches provision.py"
        reads = set(READ.findall(str(given[source])))
        assert {name for _, name in reads} == {github_name(source, prefix)}, (
            workflow_name,
            source,
            reads,
        )
        kinds = {kind for kind, _ in reads}
        if key in provision.RUNTIME_SECRET or key in GITHUB_SECRET_ONLY:
            assert kinds == {"secrets"}, (workflow_name, source)
        if key in SWITCHES:
            assert kinds == {"vars"}, (workflow_name, source)  # plain variables, true or false
    assert set(STAGING_ONLY) <= set(carried)
    assert (
        github_name("CLOUDOPTICS_ANTHROPIC_API_KEY", prefix)
        == {
            "staging": "CLOUDOPTICS_ANTHROPIC_API_KEY",
            "production": "PRODUCTION_ANTHROPIC_API_KEY",
        }[environment]
    )


def test_no_job_outside_an_environment_reads_a_carried_name() -> None:
    """A job without an environment reads repository-level secrets and variables: a carried
    name read there would hand the app whatever a repository secret of that name holds. The
    Claude GitHub App's setup asks for a repository secret ANTHROPIC_API_KEY (claude-code-action
    docs/setup.md), so Staging setup never reads that name either."""
    scripts = set().union(*SCRIPT_OUTPUTS.values())
    carried = {
        source
        for source in {*provision.RUNTIME_PLAIN.values(), *provision.RUNTIME_SECRET.values()}
        if source not in scripts
    }
    assert {"JIRA_CLIENT_SECRET", "CLOUDOPTICS_ANTHROPIC_API_KEY", "DATA_LOCATION"} <= carried
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        wf = yaml.safe_load(path.read_text(encoding="utf-8"))
        top = {k: v for k, v in wf.items() if k != "jobs"}
        assert not {n for _, n in READ.findall(str(top))} & carried, path.name
        for name, job in wf["jobs"].items():
            if not job.get("environment"):
                read = {n for _, n in READ.findall(str(job))}
                assert not read & carried, (path.name, name, read & carried)
    staging = yaml.safe_load((WORKFLOWS / "staging-setup.yml").read_text(encoding="utf-8"))
    assert "ANTHROPIC_API_KEY" not in {n for _, n in READ.findall(str(staging))}


# --- feature switches: a GitHub variable each, never the console ---------------------------

#: Switches left to the app specs (one reviewed PR sets both, ADR-036 keeps them equal), and
#: why they need no per-environment route. A new switch fails the guard below until it gets a
#: route (provision.py RUNTIME_SWITCHES and both setup workflows) or a reason here.
SPEC_SWITCHES = {
    "db_jit": "database tuning, the same in every environment (ADR-028 §6.3)",
    "do_oauth_pkce": "a protocol setting of DigitalOcean's sign-in, the same everywhere (ADR-021)",
    "costmap_split_offer": "waits for owner test T11, then goes on in both specs together",
    "guardrail_check": "follows the published access template, which both environments use",
    "costmap_aws_icons": "on; off only if counsel says no, then everywhere at once",
    "costmap_deploy": "each environment's own control is its carried workspace list",
    "costmap_deploy_judges": "runs only where deployment advice is on: the workspace list decides",
    "costmap_deploy_review": "on: Cloudboosta reviews re-platform options in every environment",
    "costmap_build_request_email": "on: staff are emailed in every environment",
    "ourside_alerts": (
        "on in staging and production, where their CLOUDOPTICS_ENVIRONMENT turns it on, and off "
        "in development and CI unless set: staff are emailed when our own AWS access fails (RB-34)"
    ),
    "rate_limit_enabled": "a protection, on everywhere; turning it off is an incident step (RB-13)",
    "billing_webhook_check_ip": (
        "a protection, on everywhere: webhooks only from the providers' published addresses "
        "(ADR-032 §5); the address lists are public settings in the specs' defaults"
    ),
}


def field_of(key: str) -> str:
    return key.removeprefix("CLOUDOPTICS_").lower()


def test_each_switch_is_off_until_its_variable_says_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never set: the setting is not on the app, so the code default (off) applies. Set: true
    or false, as a plain value on the API and the worker; deleting the variable keeps the value
    on the app (the carried cases), so `false` is how a switch goes off. Anything else is
    refused before App Platform is touched."""
    assert provision.RUNTIME_SWITCHES == SWITCHES
    assert set(SWITCHES.items()) <= set(provision.RUNTIME_PLAIN.items())
    for key in SWITCHES:
        assert Settings.model_fields[field_of(key)].default is False, key
    clear_sources(monkeypatch)
    never = staging_spec()
    provision.apply_runtime_config(never, None)
    for name in ("api", "worker"):
        assert not set(SWITCHES) & set(envs(never, name)), name
    for typed, value in (("true", "true"), ("false", "false"), (" True ", "true")):
        for source in SWITCHES.values():
            monkeypatch.setenv(source, typed)
        spec = staging_spec()
        provision.apply_runtime_config(spec, None)
        for name in ("api", "worker"):
            for key in SWITCHES:
                assert envs(spec, name)[key] == {"key": key, "value": value, "scope": "RUN_TIME"}
    monkeypatch.setenv("DATA_LOCATION", "maybe-later")
    with pytest.raises(SystemExit) as refused:
        provision.apply_runtime_config(staging_spec(), None)
    assert "DATA_LOCATION must be true or false" in str(refused.value)
    assert "maybe-later" not in str(refused.value)  # the name, never the value


#: The step of each setup job that changes the first thing outside GitHub: bootstrap.py makes a
#: new broker key or certificate and deletes the old ones (infra/aws/bootstrap.py).
AWS_STEP = {
    "staging": "Set up Cloudoptics' AWS account",
    "production": "Set up production's AWS account",
}
#: A switch value, and whether a setup run takes it: trimmed, any case, true or false; empty is
#: "not set". ASCII spaces only: the workflow's check refuses other spaces, which is stricter.
SWITCH_VALUES = {
    "": True,
    "true": True,
    "false": True,
    "TRUE": True,
    " False ": True,
    "\ttrue\n": True,
    "\ntrue": True,
    " ": False,
    "yes": False,
    "on": False,
    "1": False,
    "tru": False,
    "true false": False,
    "maybe-later": False,
}


def run_step(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """A workflow step's script as Actions runs it (``bash -e``), with only ``env``."""
    bash = shutil.which("bash")
    assert bash, "bash runs the workflow's steps"
    return subprocess.run(  # noqa: S603 - the workflow's own step
        [bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_a_bad_switch_value_stops_the_setup_run_before_anything_changes(
    environment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switches are checked in each setup job's first step, "Check the credentials are
    present": before bootstrap.py makes a new broker key and deletes the old ones, and before
    any step writes (the database, the release branch, the app). A refused value used to stop
    the run in provision.py, after the key was rotated, leaving the app on a deleted key.
    provision.py still checks (a second guard): the two agree on every value here, and the
    message names the variable, never the value."""
    workflow = yaml.safe_load((WORKFLOWS / f"{environment}-setup.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["setup"]
    names = [step.get("name") for step in job["steps"]]
    assert names[0] == "Check the credentials are present"  # nothing runs before it
    assert names.index(AWS_STEP[environment]) > 0
    check = job["steps"][0]
    prefix = "PRODUCTION_" if environment == "production" else ""
    for source in SWITCHES.values():
        assert check["env"][source] == f"${{{{ vars.{prefix}{source} }}}}", source
    (listed,) = re.findall(r"for switch in ([A-Z0-9_ ]+); do", check["run"])
    assert set(listed.split()) == set(SWITCHES.values())
    present = {name: "set" for name in {**job.get("env", {}), **check["env"]}}
    blank = {source: "" for source in SWITCHES.values()}
    assert run_step(check["run"], {**present, **blank}).returncode == 0
    every = run_step(check["run"], {**present, **dict.fromkeys(blank, "maybe-later")})
    assert every.returncode != 0
    for source in SWITCHES.values():
        assert f"{prefix}{source}" in every.stdout
    assert "maybe-later" not in every.stdout + every.stderr
    clear_sources(monkeypatch)
    for value, taken in SWITCH_VALUES.items():
        ran = run_step(check["run"], {**present, **blank, "DATA_LOCATION": value})
        assert (ran.returncode == 0) is taken, repr(value)
        monkeypatch.setenv("DATA_LOCATION", value)
        try:
            provision.supplied_settings()
            provision_takes = True
        except SystemExit:
            provision_takes = False
        assert provision_takes is taken, repr(value)


#: What the app refuses to start without when billing is on (``Settings.billing_problems``),
#: by the GitHub name each setup run reads it from (``PRODUCTION_`` in Production setup).
BILLING_REQUIRED = (
    "BILLING_STRIPE_SECRET_KEY",
    "BILLING_STRIPE_WEBHOOK_SECRET",
    "BILLING_PAYSTACK_SECRET_KEY",
    "BILLING_CATALOGUE_JSON",
    "PLATFORM_ADMIN_EMAILS",
)


def test_billing_required_is_what_the_app_cannot_start_billing_without() -> None:
    """PR #228 review round 8: the names the first step requires when billing is on are the
    GitHub names (``provision.py``'s routes) of exactly the settings without which a deployed
    app with billing on refuses to start; the optional Paystack signing secret, the design
    partners and their end date are not among them."""
    from test_billing_settings import billing_on, deployed

    deployed("production", **billing_on())  # everything set: it starts
    needed = set()
    for field in billing_on():
        if field == "billing_enabled":
            continue
        try:
            deployed("production", **billing_on(**{field: ""}))
        except ValidationError:
            needed.add(f"CLOUDOPTICS_{field.upper()}")
    routes = {**provision.RUNTIME_PLAIN, **provision.RUNTIME_SECRET}
    assert {routes[name] for name in needed} == set(BILLING_REQUIRED)


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_billing_on_without_what_it_needs_stops_the_setup_run_before_anything_changes(
    environment: str,
) -> None:
    """PR #228 review round 8 (the reviewer's opinion a): with ``BILLING_ENABLED`` true in
    GitHub, the first step, before bootstrap.py rotates the broker key, stops when a setting the
    app refuses to start billing without is missing from GitHub, and names it (the GitHub name,
    never a value). Each is read from the GitHub name the provision step reads it from. Off, or
    not set, nothing more is required. The two limits are written beside it: it is stricter
    than the app (a run keeps a value already on the app, RB-18), and it cannot see a
    ``BILLING_ENABLED`` set on the app but not in GitHub."""
    workflow = yaml.safe_load((WORKFLOWS / f"{environment}-setup.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["setup"]
    check = job["steps"][0]
    assert check["name"] == "Check the credentials are present"
    (provision_step,) = [s for s in job["steps"] if "provision.py app" in s.get("run", "")]
    for name in BILLING_REQUIRED:
        assert check["env"][name] == provision_step["env"][name], name
    assert check["env"]["BILLING_ENABLED"] == provision_step["env"]["BILLING_ENABLED"]
    (listed,) = re.findall(r"for name in ([A-Z0-9_ ]+); do", check["run"])
    assert listed.split() == list(BILLING_REQUIRED)
    text = (WORKFLOWS / f"{environment}-setup.yml").read_text(encoding="utf-8")
    comments = " ".join(
        line.strip()[1:].strip() for line in text.splitlines() if line.strip().startswith("#")
    )
    assert "Stricter than the app: a run keeps a value already on the app" in comments
    assert "Not seen: a BILLING_ENABLED set on the app but not in GitHub" in comments
    prefix = "PRODUCTION_" if environment == "production" else ""
    present = {name: "set" for name in {**job.get("env", {}), **check["env"]}}
    present.update(dict.fromkeys(SWITCHES.values(), ""))  # the other switches: not set
    # Production needs a staff address whatever billing says (the AWS access alert, #272 S2):
    # its missing is named by the step's first check, not the billing one.
    always = ALWAYS_REQUIRED[environment]
    kept = dict.fromkeys(always, "set")
    secret = "sk_test_" + "e" * 40
    for switch in ("", "false", " FALSE ", "False"):
        ran = run_step(
            check["run"],
            {**present, **dict.fromkeys(BILLING_REQUIRED, ""), **kept, "BILLING_ENABLED": switch},
        )
        assert ran.returncode == 0, (switch, ran.stdout)
    for switch in ("true", " True ", "TRUE"):
        ran = run_step(check["run"], {**present, "BILLING_ENABLED": switch})
        assert ran.returncode == 0, (switch, ran.stdout)
    for n, name in enumerate(BILLING_REQUIRED):
        if name in always:
            continue  # test_production_setup_stops_without_a_staff_address
        values = {**present, **dict.fromkeys(BILLING_REQUIRED, secret)}
        on = (" true", "TRUE\n", "\tTrue")[n % 3]  # as the switch loop reads it
        ran = run_step(check["run"], {**values, "BILLING_ENABLED": on, name: ""})
        assert ran.returncode != 0, name
        assert f"::error::{prefix}BILLING_ENABLED is true but missing" in ran.stdout
        named = ran.stdout.rsplit(":", 1)[1].split("(")[0].split()
        assert f"{prefix}{name}" in named and not any(
            f"{prefix}{other}" in named for other in BILLING_REQUIRED if other != name
        ), ran.stdout
        assert secret not in ran.stdout + ran.stderr
    every = run_step(
        check["run"],
        {**present, **dict.fromkeys(BILLING_REQUIRED, ""), **kept, "BILLING_ENABLED": "true"},
    )
    assert every.returncode != 0
    assert all(f"{prefix}{name}" in every.stdout for name in BILLING_REQUIRED if name not in always)


#: What each setup run's first step requires whatever the switches say, of BILLING_REQUIRED.
ALWAYS_REQUIRED = {"staging": set(), "production": {"PLATFORM_ADMIN_EMAILS"}}


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_production_setup_stops_without_a_staff_address(environment: str) -> None:
    """#272 review S2: with the AWS access alert on, which it is in production (its environment
    turns it on, docs/11g RB-34), production's API and worker refuse to start without a staff
    address, so Production setup's first step stops without PRODUCTION_PLATFORM_ADMIN_EMAILS,
    before anything is rotated, naming it. Staging's does not: staging starts without one,
    logging a warning, and each incident records that no one was emailed."""
    workflow = yaml.safe_load((WORKFLOWS / f"{environment}-setup.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["setup"]
    check = job["steps"][0]
    assert check["name"] == "Check the credentials are present"
    required = {
        name
        for names in re.findall(r"for v in ([A-Z0-9_ ]+); do", check["run"])
        for name in names.split()
    }
    assert ("PLATFORM_ADMIN_EMAILS" in required) is (environment == "production")
    present = {name: "set" for name in {**job.get("env", {}), **check["env"]}}
    present.update(dict.fromkeys(SWITCHES.values(), ""))
    assert run_step(check["run"], present).returncode == 0
    ran = run_step(check["run"], {**present, "PLATFORM_ADMIN_EMAILS": ""})
    if environment == "production":
        assert ran.returncode != 0
        assert (
            "::error::Missing in the production environment: PRODUCTION_PLATFORM_ADMIN_EMAILS "
            "(docs/11g RB-25)" in ran.stdout
        )
    else:
        assert ran.returncode == 0, ran.stdout


#: Values a switch may hold on the app (typed in the console), read by the app's Settings.
APP_TEXTS = [
    *("true", "false", "TRUE", "False", "yes", "No", "on", "OFF", "1", "0", "t", "F", "y", "N"),
    *(" true", "true ", "true\n", "", " ", "tru", "2", "1.0", "maybe-later"),
    *("\u00a0true", "\uff54rue", "\u0130", "yes\u200b"),
]


@pytest.mark.parametrize("text", APP_TEXTS, ids=ascii)
def test_provision_reads_a_switch_as_the_app_does(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A value kept from the console is read with the app's own rule, so writing it back as
    true or false changes nothing the app does, and a value the app refuses is known."""
    monkeypatch.setenv("CLOUDOPTICS_DATA_LOCATION", text)
    try:
        expected: bool | None = Settings().data_location
    except ValidationError as exc:
        assert {error["loc"] for error in exc.errors()} == {("data_location",)}
        expected = None
    assert provision.app_bool(text) is expected


def test_a_switch_kept_from_the_console_is_read_as_the_app_reads_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The keep rule passes a console value through. For a switch it is read as the app reads
    it: written back as true or false, and named. A value the app would refuse (it could not
    start with it, so no running deployment has it) is taken off, so the switch is off, and
    named in a warning; the run goes on, because stopping in the apply step comes after the
    broker key was rotated. An encrypted value cannot be read and is kept as it is. A GitHub
    value replaces a kept one and is not named. Names only, never values."""
    clear_sources(monkeypatch)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("NARRATIVE_ENABLED", "false")
    live = json.loads(json.dumps(staging_spec()))  # as App Platform returns it
    comps = {c["name"]: c for kind in ("services", "workers") for c in live[kind]}
    live["envs"] = [
        {"key": "CLOUDOPTICS_FX_STALE_ALERTS", "value": "On", "scope": "RUN_AND_BUILD_TIME"},
        {"key": "CLOUDOPTICS_MAPPING_RELOAD_ENABLED", "value": "maybe-app", "scope": "RUN_TIME"},
    ]
    secret = {"key": "CLOUDOPTICS_COSTMAP_MOVES", "type": "SECRET", "value": "EV[1:on]"}
    comps["api"]["envs"] += [
        {"key": "CLOUDOPTICS_DATA_LOCATION", "value": "yes", "scope": "RUN_TIME"},
        {"key": "CLOUDOPTICS_JIRA_ISSUES", "value": "maybe-api", "scope": "RUN_TIME"},
        secret,
    ]
    comps["worker"]["envs"] += [
        {"key": "CLOUDOPTICS_DATA_LOCATION", "value": "N", "scope": "RUN_TIME"},
        {"key": "CLOUDOPTICS_JIRA_ISSUES", "value": "true", "scope": "RUN_TIME"},
        {"key": "CLOUDOPTICS_COSTMAP_MOVES", "value": " true", "scope": "RUN_TIME"},
        {"key": "CLOUDOPTICS_NARRATIVE_ENABLED", "value": "maybe-kept", "scope": "RUN_TIME"},
    ]
    spec = staging_spec()
    reported = provision.apply_runtime_config(spec, live)
    api, worker = envs(spec, "api"), envs(spec, "worker")
    switch = {"scope": "RUN_TIME"}
    assert api["CLOUDOPTICS_DATA_LOCATION"] == {
        "key": "CLOUDOPTICS_DATA_LOCATION",
        "value": "true",
        **switch,
    }
    assert worker["CLOUDOPTICS_DATA_LOCATION"]["value"] == "false"
    for comp in (api, worker):
        assert comp["CLOUDOPTICS_FX_STALE_ALERTS"] == {
            "key": "CLOUDOPTICS_FX_STALE_ALERTS",
            "value": "true",
            **switch,
        }
        assert "CLOUDOPTICS_MAPPING_RELOAD_ENABLED" not in comp
        assert comp["CLOUDOPTICS_NARRATIVE_ENABLED"]["value"] == "false"  # from GitHub
    assert "CLOUDOPTICS_JIRA_ISSUES" not in api
    assert worker["CLOUDOPTICS_JIRA_ISSUES"]["value"] == "true"
    assert api["CLOUDOPTICS_COSTMAP_MOVES"] == secret
    assert "CLOUDOPTICS_COSTMAP_MOVES" not in worker
    assert reported == [
        "(app):CLOUDOPTICS_FX_STALE_ALERTS",
        "(app):CLOUDOPTICS_MAPPING_RELOAD_ENABLED",
        "api:CLOUDOPTICS_JIRA_ISSUES",
        "worker:CLOUDOPTICS_COSTMAP_MOVES",
    ]
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert (
        "switch values written back as true or false, read as the app reads them: "
        "(app):CLOUDOPTICS_FX_STALE_ALERTS, api:CLOUDOPTICS_DATA_LOCATION, "
        "worker:CLOUDOPTICS_DATA_LOCATION"
    ) in lines
    assert (
        "::warning::switch values the app would refuse, taken off the app (off until the "
        "GitHub variable says true): (app):CLOUDOPTICS_MAPPING_RELOAD_ENABLED, "
        "api:CLOUDOPTICS_JIRA_ISSUES, worker:CLOUDOPTICS_COSTMAP_MOVES"
    ) in lines
    assert (
        "moved from the app's level to api and worker (scope RUN_TIME): CLOUDOPTICS_FX_STALE_ALERTS"
    ) in lines
    for value in ("maybe-app", "maybe-api", "maybe-kept", "EV[1:on]"):
        assert value not in out, value
    # The next run finds nothing to read again.
    again = json.loads(json.dumps(spec))
    provision.apply_runtime_config(staging_spec(), again)
    assert "switch values" not in capsys.readouterr().out


def test_an_app_level_value_only_the_build_saw_is_not_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An app-level value scoped BUILD_TIME never reached the running app ("Made available only
    at build-time", DigitalOcean): moving it to RUN_TIME would turn on what was never on. It is
    left out, so the removal report names it. RUN_TIME and RUN_AND_BUILD_TIME (the default
    when no scope is given) move."""
    clear_sources(monkeypatch)
    live = staging_spec()
    live["envs"] = [
        {"key": "CLOUDOPTICS_JIRA_ISSUES", "value": "true", "scope": "BUILD_TIME"},
        {"key": "CLOUDOPTICS_DATA_LOCATION", "value": "true", "scope": "RUN_AND_BUILD_TIME"},
        {"key": "CLOUDOPTICS_COSTMAP_MOVES", "value": "true", "scope": "RUN_TIME"},
        {"key": "CLOUDOPTICS_FX_STALE_ALERTS", "value": "true"},
    ]
    spec = staging_spec()
    reported = provision.apply_runtime_config(spec, live)
    for name in ("api", "worker"):
        found = envs(spec, name)
        assert "CLOUDOPTICS_JIRA_ISSUES" not in found, name
        for key in (
            "CLOUDOPTICS_DATA_LOCATION",
            "CLOUDOPTICS_COSTMAP_MOVES",
            "CLOUDOPTICS_FX_STALE_ALERTS",
        ):
            assert found[key] == {"key": key, "value": "true", "scope": "RUN_TIME"}, (name, key)
    assert "(app):CLOUDOPTICS_JIRA_ISSUES" not in reported
    assert "(app):CLOUDOPTICS_JIRA_ISSUES" in provision.settings_dropped(spec, live)


def test_every_switch_has_a_route_or_a_reason() -> None:
    switches = {n for n, f in Settings.model_fields.items() if f.annotation is bool}
    routed = {field_of(key) for key in provision.MANAGED}
    assert {field_of(key) for key in SWITCHES} <= routed
    assert {"kms_required", "cfn_quick_create_enabled"} <= routed  # bootstrap.py, provision.py
    for name in sorted(switches - routed):
        assert name in SPEC_SWITCHES, (
            f"{name}: give it a route (provision.py RUNTIME_SWITCHES, both setup workflows, "
            "docs/11g RB-18) or a reason in SPEC_SWITCHES"
        )
    assert set(SPEC_SWITCHES) <= switches - routed


# --- what the run says: names only ---------------------------------------------------------


def test_spec_values_changed_in_the_console_are_named_when_put_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A console change to a value the spec sets is undone by the next run: named, not
    silent. Secrets are left out (App Platform returns them encrypted, so they always differ),
    and so are carried settings (they come from GitHub or are kept)."""
    clear_sources(monkeypatch)
    live = json.loads(json.dumps(staging_spec()))  # as App Platform returns it
    comps = {c["name"]: c for kind in ("services", "workers", "static_sites") for c in live[kind]}
    for comp, key, value in (
        ("api", "CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED", "2.4.0"),
        ("site", "SITE_LEGAL_PAGES", "on"),
        ("api", "CLOUDOPTICS_APP_DATABASE_URL", "EV[1:other]"),
    ):
        (env,) = [e for e in comps[comp]["envs"] if e["key"] == key]
        env["value"] = value
    comps["worker"]["envs"].append({"key": "CLOUDOPTICS_KMS_REQUIRED", "value": "true"})
    # Carried values changed through GitHub, not the console: a new id, a switch turned off.
    for name in ("api", "worker"):
        comps[name]["envs"] += [
            {"key": "CLOUDOPTICS_JIRA_CLIENT_ID", "value": "client-old", "scope": "RUN_TIME"},
            {"key": "CLOUDOPTICS_DATA_LOCATION", "value": "true", "scope": "RUN_TIME"},
        ]
    monkeypatch.setenv("JIRA_CLIENT_ID", "client-new")
    monkeypatch.setenv("DATA_LOCATION", "false")
    spec = staging_spec()
    provision.apply_runtime_config(spec, live)
    assert envs(spec, "worker")["CLOUDOPTICS_JIRA_CLIENT_ID"]["value"] == "client-new"
    assert provision.settings_reverted(spec, live) == [
        "api:CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED",
        "site:SITE_LEGAL_PAGES",
    ]
    assert provision.settings_reverted(spec, None) == []
    assert provision.settings_reverted(spec, json.loads(json.dumps(spec))) == []


#: Comma-separated values GitHub would mask only as a whole string.
LISTS = {
    "PLATFORM_ADMIN_EMAILS": "staff-a@example.com, staff-b@example.com",
    "FX_RATE_OWNER_EMAILS": "owner@example.com",
    "ALERT_EMAILS": "oncall@example.com,founder@example.com",
    "MAP_GATE_EXCLUDED_WORKSPACES": (
        "0b5d3f3e-8f7c-4f1e-9a51-6d1f0c2a7b11,5e2b9c1a-3d4f-4a6b-8c7d-9e0f1a2b3c4d"
    ),
    "BILLING_DESIGN_PARTNERS": (
        "7c1e2d3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f, 1f2e3d4c-5b6a-4978-8a9b-0c1d2e3f4a5b"
    ),
}


def test_each_item_of_a_list_is_masked_on_its_own_before_anything_is_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """GitHub's redaction "largely relies on finding an exact match": an address split out of a
    secret list would print in clear. Each item is registered with ::add-mask:: as well as the
    whole string, before the run prints anything."""
    clear_sources(monkeypatch)
    scripts = set().union(*SCRIPT_OUTPUTS.values())
    lists = {
        source
        for key, source in {**provision.RUNTIME_PLAIN, **provision.RUNTIME_SECRET}.items()
        if key.endswith(("_EMAILS", "_WORKSPACES")) and source not in scripts
    }
    assert lists | {"ALERT_EMAILS"} <= set(provision.LIST_SOURCES)
    for source, value in LISTS.items():
        monkeypatch.setenv(source, value)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    provision.apply_runtime_config(staging_spec(), None)
    lines = capsys.readouterr().out.splitlines()
    masks = [line.removeprefix("::add-mask::") for line in lines if line.startswith("::add-mask::")]
    expected = set(LISTS.values()) | {
        item.strip() for value in LISTS.values() for item in value.split(",")
    }
    assert set(masks) == expected
    assert lines[: len(masks)] == [f"::add-mask::{m}" for m in masks]  # masked first
    monkeypatch.delenv("GITHUB_ACTIONS")
    provision.apply_runtime_config(staging_spec(), None)
    assert "::add-mask::" not in capsys.readouterr().out  # nothing to mask off Actions


class StagingTeam:
    """DigitalOcean as Staging setup's `provision.py app` sees it, with the app already live."""

    def __init__(self, live: dict[str, Any]) -> None:
        self.app = {"id": "app-1", "spec": live}
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        self.calls.append((method, path, body))
        if path.startswith("/apps?"):
            return {"apps": [self.app]}
        if path == "/databases" and method == "GET":
            cluster = {
                "id": "db-1",
                "name": "cloudoptics-pg",
                "status": "online",
                "size": "db-s-1vcpu-1gb",
                "num_nodes": 1,
                "connection": {"host": "db.example", "port": 25060},
            }
            return {"databases": [cluster]}
        if path.startswith("/projects"):
            return {"projects": [{"id": "proj-1", "name": "Cloudoptics"}]}
        if path == "/databases/db-1/dbs":
            return {"dbs": [{"name": "cloudoptics"}]}
        if path == "/databases/db-1/users":
            users = [
                {"name": "doadmin", "password": "p1"},
                {"name": "cloudoptics_app", "password": "p2"},
            ]
            return {"users": users}
        if method == "PUT" and path == "/apps/app-1":
            return {"app": {"id": "app-1", **body}}
        return {}

    def sent_spec(self) -> dict[str, Any]:
        (sent,) = [b for m, p, b in self.calls if (m, p) == ("PUT", "/apps/app-1")]
        spec: dict[str, Any] = sent["spec"]
        return spec


def test_the_run_names_what_it_moves_removes_and_puts_back_and_never_a_value(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`provision.py app` against a live app with settings typed at every level: its log names
    each one (moved, removed, put back) and prints no value. A kept setting is never named as
    removed: the report is made after the kept values are back."""
    clear_sources(monkeypatch)
    for var in ("ALERT_EMAILS", "DB_STANDBY", "GITHUB_ENV"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    live = json.loads(json.dumps(staging_spec()))  # as App Platform returns it
    comps = {
        c["name"]: c for kind in ("services", "workers", "jobs", "static_sites") for c in live[kind]
    }
    live["envs"] = [
        {"key": "CLOUDOPTICS_JIRA_CLIENT_SECRET", "type": "SECRET", "value": "EV[1:at-app-level]"},
        {"key": "TYPED_AT_APP_LEVEL", "value": "app-level-value"},
        {"key": "CLOUDOPTICS_JIRA_ISSUES", "value": "build-only", "scope": "BUILD_TIME"},
    ]
    comps["api"]["envs"].append({"key": "CLOUDOPTICS_TYPED_IN_CONSOLE", "value": "api-typed"})
    comps["api"]["envs"].append({"key": "CLOUDOPTICS_DATA_LOCATION", "value": "Yes"})
    comps["worker"]["envs"].append({"key": "CLOUDOPTICS_COSTMAP_MOVES", "value": "on-ish"})
    for name in ("api", "worker"):
        kept = {"key": "CLOUDOPTICS_FX_RATE_OWNER_EMAILS", "type": "SECRET", "value": "EV[1:kept]"}
        comps[name]["envs"].append(kept)
    comps["migrate"]["envs"].append({"key": "TYPED_ON_MIGRATE", "value": "migrate-typed"})
    comps["site"]["envs"].append({"key": "TYPED_ON_SITE", "value": "site-typed"})
    for comp, key, value in (
        ("api", "CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED", "9.9.9"),
        ("site", "SITE_LEGAL_PAGES", "legal-typed"),
    ):
        (env,) = [e for e in comps[comp]["envs"] if e["key"] == key]
        env["value"] = value
    team = StagingTeam(live)
    monkeypatch.setattr(provision, "call", team)
    provision.deploy_app()
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert (
        "moved from the app's level to api and worker (scope RUN_TIME): "
        "CLOUDOPTICS_JIRA_CLIENT_SECRET"
    ) in lines
    assert (
        "::warning::settings removed from the app (not carried): "
        "(app):CLOUDOPTICS_JIRA_ISSUES, (app):TYPED_AT_APP_LEVEL, "
        "api:CLOUDOPTICS_TYPED_IN_CONSOLE, migrate:TYPED_ON_MIGRATE, site:TYPED_ON_SITE"
    ) in lines
    assert (
        "switch values written back as true or false, read as the app reads them: "
        "api:CLOUDOPTICS_DATA_LOCATION"
    ) in lines
    assert (
        "::warning::switch values the app would refuse, taken off the app (off until the "
        "GitHub variable says true): worker:CLOUDOPTICS_COSTMAP_MOVES"
    ) in lines
    assert (
        "::warning::settings put back to the app spec's value (changed in the console): "
        "api:CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED, site:SITE_LEGAL_PAGES"
    ) in lines
    for value in (
        "EV[1:at-app-level]",
        "app-level-value",
        "api-typed",
        "EV[1:kept]",
        "migrate-typed",
        "site-typed",
        "9.9.9",
        "legal-typed",
        "build-only",
        "on-ish",
    ):
        assert value not in out, value
    sent = team.sent_spec()
    assert not sent.get("envs")
    for name in ("api", "worker"):
        assert envs(sent, name)["CLOUDOPTICS_JIRA_CLIENT_SECRET"] == {
            "key": "CLOUDOPTICS_JIRA_CLIENT_SECRET",
            "type": "SECRET",
            "value": "EV[1:at-app-level]",
            "scope": "RUN_TIME",
        }
        assert envs(sent, name)["CLOUDOPTICS_FX_RATE_OWNER_EMAILS"]["value"] == "EV[1:kept]"


# --- production starts on what its setup run carries ---------------------------------------

ACCOUNT = "210987654321"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/CloudopticsProductionBroker"
BUCKET = f"https://cloudoptics-public-{ACCOUNT}.s3.eu-west-2.amazonaws.com/cfn/v1"
ANYWHERE = f"arn:aws:rolesanywhere:eu-west-2:{ACCOUNT}"
#: What bootstrap.py writes to GITHUB_ENV on production's first run (kms required, Roles
#: Anywhere, the defaults of Production setup).
BOOTSTRAP_PRODUCTION = {
    "CLOUDOPTICS_AWS_BROKER_ROLE_ARN": ROLE,
    "CLOUDOPTICS_BROKER_CREDENTIALS": "roles_anywhere",
    "CLOUDOPTICS_ROLES_ANYWHERE_TRUST_ANCHOR_ARN": f"{ANYWHERE}:trust-anchor/a",
    "CLOUDOPTICS_ROLES_ANYWHERE_PROFILE_ARN": f"{ANYWHERE}:profile/p",
    "CLOUDOPTICS_ROLES_ANYWHERE_ROLE_ARN": ROLE,
    "CLOUDOPTICS_ROLES_ANYWHERE_CERTIFICATE": "Q0VSVA==",
    "CLOUDOPTICS_ROLES_ANYWHERE_PRIVATE_KEY": "S0VZ",
    "CLOUDOPTICS_CFN_BILLING_TEMPLATE_URL": f"{BUCKET}/billing-role.yaml",
    "CLOUDOPTICS_CFN_RESOURCE_TEMPLATE_URL": f"{BUCKET}/resource-role.yaml",
    "CLOUDOPTICS_KMS_KEY_ID": f"arn:aws:kms:eu-west-2:{ACCOUNT}:key/k",
    "CLOUDOPTICS_KMS_REQUIRED": "true",
}
PRODUCTION_CLUSTER = {
    "APP_DATABASE_URL": "postgresql://cloudoptics_app:p@db.example:25060/cloudoptics",
    "OWNER_DATABASE_URL": "postgresql://doadmin:p@db.example:25060/cloudoptics",
    "LOCAL_DATA_KEY": base64.b64encode(b"k" * 32).decode(),
    "PUBLIC_HOST": "cloudoptics.example.com",
    "RELEASE_DIGEST": "sha256:" + "c" * 64,
    "RELEASE_BRANCH": "production/" + "a" * 40,
}


def required_by_production_setup() -> set[str]:
    """The values Production setup's first step refuses to go on without."""
    job = yaml.safe_load((WORKFLOWS / "production-setup.yml").read_text(encoding="utf-8"))
    (check,) = [
        s
        for s in job["jobs"]["setup"]["steps"]
        if s.get("name") == "Check the credentials are present"
    ]
    return {
        name
        for names in re.findall(r"for v in ([A-Z0-9_ ]+); do", check["run"])
        for name in names.split()
    }


def start_up_checks() -> list[str]:
    """Every public ``require_*`` method of ``Settings``: the start-up checks the API and the
    worker make beyond the validators (``require_aws_connection_settings``; #200 adds
    ``require_identity_settings``)."""
    return sorted(
        name
        for name in dir(Settings)
        if name.startswith("require_") and callable(getattr(Settings, name))
    )


def test_the_start_up_guard_sees_the_checks_the_api_and_the_worker_make() -> None:
    """The guard below calls every check ``start_up_checks`` finds. This keeps that honest:
    it finds some, and every method main.py and worker.py call on their ``settings`` at
    start-up (``settings.<name>(``) is one of them, so a check by another name fails here.
    Not seen: a check made on the settings some other way, or outside ``Settings``."""
    checks = start_up_checks()
    assert checks, "no require_* method on Settings: the guard would check the validators only"
    src = ROOT / "apps" / "api" / "src" / "cloudoptics"
    called = {
        name
        for entry in ("main.py", "worker.py")
        for name in re.findall(r"\bsettings\.(\w+)\(", (src / entry).read_text(encoding="utf-8"))
    }
    assert called, "main.py and worker.py call no start-up check on their settings"
    assert called <= set(checks), (
        f"{sorted(called - set(checks))}: name a start-up check require_* on Settings, "
        "so the guard below runs it"
    )


def test_production_starts_on_what_its_first_setup_run_carries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production's API and worker settings, built from exactly what a first Production setup
    run supplies (bootstrap.py's outputs and the values its "Check the credentials are
    present" step requires), pass ``Settings()`` (its validators) and every public
    ``require_*`` method of ``Settings``. So a setting that either refuses to start without
    needs a route (provision.py, production-setup.yml) and a place in that step: the keep
    rule has nothing to keep on the first run, and Deploy production's promote step passes no
    carried value (RB-25, "A release that adds a required setting"). Not seen: a start-up
    check made elsewhere (see the test above)."""
    assert set(BOOTSTRAP_PRODUCTION) <= SCRIPT_OUTPUTS["infra/aws/bootstrap.py"]
    required = required_by_production_setup()
    assert {"WORKOS_API_KEY", "WORKOS_CLIENT_ID", "POSTMARK_API"} <= required
    clear_sources(monkeypatch)
    for source, value in BOOTSTRAP_PRODUCTION.items():
        monkeypatch.setenv(source, value)
    for source in required & every_source():
        monkeypatch.setenv(source, "0123456789abcdef" * 4)
    provision.use_environment("production")
    try:
        spec = provision.render_spec(PRODUCTION_CLUSTER)
        provision.apply_runtime_config(spec, None)
    finally:
        provision.use_environment("staging")
    for name in ("api", "worker"):
        for var in [v for v in os.environ if v.upper().startswith("CLOUDOPTICS_")]:
            monkeypatch.delenv(var)
        for key, env in envs(spec, name).items():
            monkeypatch.setenv(key, str(env["value"]))
        try:
            settings = Settings()
            for check in start_up_checks():
                getattr(settings, check)()
        except (ValueError, RuntimeError) as exc:
            pytest.fail(
                f"production's {name} would not start on what Production setup carries: {exc}. "
                "Give the setting a route (provision.py, production-setup.yml) and add it to "
                "the 'Check the credentials are present' step."
            )
        assert settings.environment == "production"
