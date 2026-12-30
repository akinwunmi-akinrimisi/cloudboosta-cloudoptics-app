"""infra/digitalocean/provision.py: runtime settings are applied and never silently dropped."""

import copy
import importlib.util
import re
import typing
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import SecretStr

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

#: Carried since SETTINGS-CARRY: app setting -> (the GitHub name in staging, a secret).
CARRIED = {
    "CLOUDOPTICS_JIRA_CLIENT_ID": ("JIRA_CLIENT_ID", False),
    "CLOUDOPTICS_JIRA_CLIENT_SECRET": ("JIRA_CLIENT_SECRET", True),
    "CLOUDOPTICS_FX_RATE_OWNER_EMAILS": ("FX_RATE_OWNER_EMAILS", True),
    "CLOUDOPTICS_ANTHROPIC_API_KEY": ("ANTHROPIC_API_KEY", True),
    "CLOUDOPTICS_MAP_GATE_EXCLUDED_WORKSPACES": ("MAP_GATE_EXCLUDED_WORKSPACES", False),
    "CLOUDOPTICS_COSTMAP_DEPLOY_WORKSPACES": ("COSTMAP_DEPLOY_WORKSPACES", False),
    "CLOUDOPTICS_COSTMAP_MOVES_WORKSPACES": ("COSTMAP_MOVES_WORKSPACES", False),
    "CLOUDOPTICS_COSTMAP_ROUNDTRIP_WORKSPACE": ("COSTMAP_ROUNDTRIP_WORKSPACE", False),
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
    monkeypatch.setenv(source, "value-1")
    supplied = staging_spec()
    provision.apply_runtime_config(supplied, None)
    for name in ("api", "worker"):
        env = envs(supplied, name)[key]
        expected = {"key": key, "value": "value-1", "scope": "RUN_TIME"}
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
    spec = staging_spec()
    provision.apply_runtime_config(spec, live)
    assert provision.settings_dropped(spec, live) == [
        "(app):APP_LEVEL_SETTING",
        "api:CLOUDOPTICS_TYPED_IN_CONSOLE",
        "worker:CLOUDOPTICS_TYPED_IN_CONSOLE",
    ]
    assert provision.settings_dropped(spec, None) == []
    assert provision.settings_dropped(spec, copy.deepcopy(spec)) == []


# Settings whose names say they hold a secret or addresses, or differ per environment.
SECRET_NAME = re.compile(r"_(key|secret|token|password|emails)$")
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
        assert {name for _, name in reads} == {prefix + source}, (workflow_name, source, reads)
        if key in provision.RUNTIME_SECRET:
            assert {kind for kind, _ in reads} == {"secrets"}, (workflow_name, source)
    assert set(STAGING_ONLY) <= set(carried)
