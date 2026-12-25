"""Production is a separate environment (ADR-036, docs/11g RB-25), and stays one.

CI fails when production and staging would share a name, a database, a DigitalOcean team, an
AWS account, a broker role or a secret source; when production's app spec drifts from
staging's in anything but the lines ADR-036 allows; and when Deploy production could run on a
push, from another branch, or without verifying the image's signature. No DigitalOcean, AWS or
GitHub call is made: the API clients are fakes.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
INFRA = ROOT / "infra"
WORKFLOWS = ROOT / ".github" / "workflows"
STAGING_SPEC = INFRA / "digitalocean" / "app.yaml"
PRODUCTION_SPEC = INFRA / "digitalocean" / "app.production.yaml"
RELEASE_SCRIPT = ROOT / "scripts" / "production-release.sh"
REPO = "akinwunmi-akinrimisi/cloudboosta-cloudoptics-app"
SIGNER = (
    "https://github.com/${{ github.repository }}/.github/workflows/container.yml@refs/heads/main"
)
ISSUER = "https://token.actions.githubusercontent.com"
COMMIT = "a" * 40
OLD_COMMIT = "b" * 40
DIGEST = "sha256:" + "c" * 64
OLD_DIGEST = "sha256:" + "d" * 64


def load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


provision = load("provision_prod", INFRA / "digitalocean" / "provision.py")
bootstrap = load("bootstrap_prod", INFRA / "aws" / "bootstrap.py")


def yaml_file(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def workflow(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml_file(WORKFLOWS / name)
    return loaded


def triggers(wf: dict[str, Any]) -> dict[str, Any]:
    on = wf.get("on", wf.get(True))  # YAML 1.1 reads a bare `on` as true
    return on if isinstance(on, dict) else {on: None}


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> Any:
    """provision.py working on production, put back to staging afterwards."""
    provision.use_environment("production")
    monkeypatch.setenv("PUBLIC_HOST", "cloudoptics.example.com")
    monkeypatch.delenv("GITHUB_ENV", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    yield provision
    provision.use_environment("staging")


# --- the app spec: production mirrors staging --------------------------------------------


def staging_host() -> str:
    hosts = [d["domain"] for d in yaml_file(STAGING_SPEC)["domains"] if d["type"] == "PRIMARY"]
    assert len(hosts) == 1
    return str(hosts[0])


def replace_strings(value: Any, old: str, new: str) -> Any:
    if isinstance(value, str):
        return value.replace(old, new)
    if isinstance(value, list):
        return [replace_strings(v, old, new) for v in value]
    if isinstance(value, dict):
        return {k: replace_strings(v, old, new) for k, v in value.items()}
    return value


def components(spec: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for kind in ("services", "workers", "jobs") for c in spec.get(kind, [])]


def expected_production_spec() -> dict[str, Any]:
    """Staging's spec with exactly the differences ADR-036 allows, nothing else."""
    spec = replace_strings(yaml_file(STAGING_SPEC), staging_host(), "__PUBLIC_HOST__")
    spec["name"] = "cloudoptics-production"
    spec["domains"] = [{"domain": "__PUBLIC_HOST__", "type": "PRIMARY"}]  # no zone (RB-25)
    for comp in components(spec):
        comp["image"] = {k: v for k, v in comp["image"].items() if k != "tag"}
        comp["image"]["digest"] = "__RELEASE_DIGEST__"
        for env in comp.get("envs", []):
            if env["key"] == "CLOUDOPTICS_ENVIRONMENT":
                env["value"] = "production"
    for site in spec.get("static_sites", []):
        site["git"]["branch"] = "__RELEASE_BRANCH__"
    return spec


def test_production_spec_differs_from_staging_only_where_adr_036_allows() -> None:
    """Sizes, instance counts, pools, alerts, health checks, routes and switches are the
    same: what staging proves is what production runs."""
    assert yaml_file(PRODUCTION_SPEC) == expected_production_spec()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s["services"][0].update(instance_size_slug="apps-s-1vcpu-0.5gb"),
        lambda s: s["workers"][0].update(instance_count=2),
        lambda s: s["services"][0]["image"].update(tag="main"),
        lambda s: s["static_sites"][0]["git"].update(branch="main"),
        lambda s: s["services"][0]["envs"].append({"key": "X", "value": "y"}),
        lambda s: s.update(name="cloudoptics-staging"),
    ],
)
def test_the_parity_check_catches_a_drift(mutate: Any) -> None:
    drifted = copy.deepcopy(yaml_file(PRODUCTION_SPEC))
    mutate(drifted)
    assert drifted != expected_production_spec()


def test_production_runs_one_release_by_digest_never_a_moving_tag() -> None:
    spec = yaml_file(PRODUCTION_SPEC)
    for comp in components(spec):
        assert comp["image"]["digest"] == "__RELEASE_DIGEST__"
        assert "tag" not in comp["image"]
    assert {s["git"]["branch"] for s in spec["static_sites"]} == {"__RELEASE_BRANCH__"}
    for comp in components(spec):
        for env in comp.get("envs", []):
            assert staging_host() not in str(env.get("value", ""))


def test_no_secret_value_is_written_in_either_spec() -> None:
    """Database URLs and the data key are filled from each environment's own cluster."""
    for path in (STAGING_SPEC, PRODUCTION_SPEC):
        for comp in components(yaml_file(path)):
            for env in comp.get("envs", []):
                if env.get("type") == "SECRET":
                    assert re.fullmatch(r"__[A-Z_]+__", str(env["value"])), (path, env["key"])


# --- names: nothing shared ------------------------------------------------------------------


def test_digitalocean_names_differ_and_staging_keeps_its_own() -> None:
    staging, prod = provision.ENVIRONMENTS["staging"], provision.ENVIRONMENTS["production"]
    assert (staging.project, staging.db_cluster, staging.app_name, staging.spec.name) == (
        "Cloudoptics",
        "cloudoptics-pg",
        "cloudoptics-staging",
        "app.yaml",
    )
    for field in ("project", "db_cluster", "app_name", "spec", "project_environment"):
        assert getattr(staging, field) != getattr(prod, field), field
    assert not prod.db_cluster.startswith(staging.db_cluster + "-")  # restore-test prefixes
    assert yaml_file(prod.spec)["name"] == prod.app_name
    assert yaml_file(staging.spec)["name"] == staging.app_name
    assert (prod.db_size, prod.pinned_release, staging.pinned_release) == (
        "db-s-1vcpu-2gb",
        True,
        False,
    )


def test_aws_names_differ_and_staging_keeps_its_own() -> None:
    staging, prod = bootstrap.NAMES["staging"], bootstrap.NAMES["production"]
    assert (staging.role, staging.user, staging.kms_alias) == (
        "CloudopticsBroker",
        "cloudoptics-staging-broker",
        "alias/cloudoptics-staging-secrets",
    )
    for field in staging._fields:
        assert getattr(staging, field) != getattr(prod, field), field
    assert not set(staging.trust_anchors) & set(prod.trust_anchors)


# --- one DigitalOcean team per environment ------------------------------------------------


class FakeDO:
    """The DigitalOcean API of one team."""

    def __init__(self, apps: list[str], clusters: list[str]) -> None:
        self.apps = apps
        self.clusters = clusters
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        self.calls.append((method, path, body))
        if path.startswith("/apps?"):
            return {"apps": [{"id": f"id-{n}", "spec": {"name": n}} for n in self.apps]}
        if path == "/databases":
            return {"databases": [{"id": f"db-{n}", "name": n} for n in self.clusters]}
        return {}


@pytest.mark.parametrize("env", ["staging", "production"])
def test_a_token_that_sees_the_other_environment_is_refused(
    env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    provision.use_environment(env)
    try:
        other = provision.other_environments()[0]
        for apps, clusters in (([other.app_name], []), ([], [other.db_cluster])):
            monkeypatch.setattr(provision, "call", FakeDO(apps, clusters))
            with pytest.raises(SystemExit, match="separate DigitalOcean teams"):
                provision.refuse_shared_team()
        own = provision.ENVIRONMENTS[env]
        monkeypatch.setattr(provision, "call", FakeDO([own.app_name], [own.db_cluster]))
        provision.refuse_shared_team()  # its own team: fine
    finally:
        provision.use_environment("staging")


def test_creating_the_database_refuses_a_shared_team_before_anything_is_made(
    production: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = FakeDO(["cloudoptics-staging"], ["cloudoptics-pg"])
    monkeypatch.setattr(provision, "call", api)
    with pytest.raises(SystemExit, match="separate DigitalOcean teams"):
        provision.ensure_database(wait=False)
    assert {m for m, _, _ in api.calls} == {"GET"}


class ProductionTeam:
    """Production's team: an online cluster, maybe an app, deployments and rollbacks."""

    def __init__(self, app: dict[str, Any] | None = None) -> None:
        self.app = app
        self.calls: list[tuple[str, str, Any]] = []
        self.deployments: list[dict[str, Any]] = []
        self.valid = True

    def cluster(self) -> dict[str, Any]:
        return {
            "id": "db-1",
            "name": "cloudoptics-production-pg",
            "status": "online",
            "size": "db-s-1vcpu-2gb",
            "num_nodes": 1,
            "connection": {"host": "prod-db.example", "port": 25060},
        }

    def __call__(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        self.calls.append((method, path, body))
        if path.startswith("/apps?"):
            return {"apps": [self.app] if self.app else []}
        if path == "/databases" and method == "GET":
            return {"databases": [self.cluster()]}
        if path.startswith("/projects"):
            return {"projects": [{"id": "proj-1", "name": "Cloudoptics Production"}]}
        if path == "/databases/db-1/dbs":
            return {"dbs": [{"name": "cloudoptics"}]}
        if path == "/databases/db-1/users":
            return {
                "users": [
                    {"name": "doadmin", "password": "p1"},
                    {"name": "cloudoptics_app", "password": "p2"},
                ]
            }
        if path.endswith("/deployments?per_page=20"):
            return {"deployments": self.deployments}
        if path.endswith("/rollback/validate"):
            return {"valid": self.valid}
        if method == "POST" and path == "/apps":
            return {"app": {"id": "app-1", **body}}
        if method == "PUT" and path.startswith("/apps/"):
            return {"app": {"id": path.split("/")[2], **body}}
        if path.startswith("/apps/") and path.endswith("/alerts"):
            return {"alerts": []}
        return {}

    def sent_spec(self) -> dict[str, Any]:
        sent = [
            b for m, p, b in self.calls if (m, p) in (("POST", "/apps"), ("PUT", "/apps/app-1"))
        ]
        assert len(sent) == 1
        spec: dict[str, Any] = sent[0]["spec"]
        return spec


def release_env(monkeypatch: pytest.MonkeyPatch, commit: str = COMMIT) -> None:
    monkeypatch.setenv("RELEASE_COMMIT", commit)
    monkeypatch.setenv("RELEASE_DIGEST", DIGEST)
    monkeypatch.delenv("ALERT_EMAILS", raising=False)
    for var in (*provision.RUNTIME_PLAIN.values(), *provision.RUNTIME_SECRET.values()):
        monkeypatch.delenv(var, raising=False)


def test_production_app_runs_the_release_on_its_own_database_and_host(
    production: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = ProductionTeam()
    monkeypatch.setattr(provision, "call", team)
    release_env(monkeypatch)
    provision.deploy_app()
    spec = team.sent_spec()
    text = json.dumps(spec)
    assert not provision.PLACEHOLDER.findall(text)
    assert staging_host() not in text
    assert spec["name"] == "cloudoptics-production"
    assert spec["domains"] == [{"domain": "cloudoptics.example.com", "type": "PRIMARY"}]
    assert {c["image"]["digest"] for c in components(spec)} == {DIGEST}
    assert {s["git"]["branch"] for s in spec["static_sites"]} == {f"production/{COMMIT}"}
    urls = [e["value"] for c in components(spec) for e in c.get("envs", []) if "URL" in e["key"]]
    assert all("prod-db.example" in u for u in urls if u.startswith("postgresql://"))
    assert provision.live_release({"spec": spec}) == (COMMIT, DIGEST)
    created = next(b for m, p, b in team.calls if (m, p) == ("POST", "/apps"))
    assert created["project_id"] == "proj-1"
    assert ("PUT", "/databases/db-1/firewall", {"rules": [{"type": "app", "value": "app-1"}]}) in (
        team.calls
    )


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"RELEASE_DIGEST": "main"}, "RELEASE_DIGEST"),
        ({"RELEASE_COMMIT": "abc"}, "RELEASE_COMMIT"),
        ({"PUBLIC_HOST": ""}, "PUBLIC_HOST"),
        ({"PUBLIC_HOST": "not a host"}, "PUBLIC_HOST"),
    ],
)
def test_production_refuses_an_unpinned_release_or_no_host(
    production: Any, monkeypatch: pytest.MonkeyPatch, env: dict[str, str], message: str
) -> None:
    team = ProductionTeam()
    monkeypatch.setattr(provision, "call", team)
    release_env(monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit, match=message):
        provision.deploy_app()
    assert not [c for c in team.calls if c[0] in ("POST", "PUT") and c[1].startswith("/apps")]


def test_production_refuses_staging_s_host(
    production: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PUBLIC_HOST", staging_host().upper())
    with pytest.raises(SystemExit, match="is staging's host"):
        provision.public_host()


def test_staging_still_deploys_the_main_tag_from_its_own_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert provision.ENV.name == "staging"
    assert provision.public_url() == f"https://{staging_host()}"
    spec = provision.render_spec({})
    assert {c["image"].get("tag") for c in components(spec)} == {"main"}
    assert provision.live_release(spec) is None


def test_trial_branches_are_for_staging_only(production: Any) -> None:
    with pytest.raises(SystemExit, match="staging trial deploys"):
        provision.main(["provision.py", "app", "--branch", "feature"])


def test_the_standby_is_production_only_and_autoscaling_is_on(
    production: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = ProductionTeam()
    monkeypatch.setattr(provision, "call", team)
    monkeypatch.setenv("DB_STANDBY", "on")
    provision.configure_database(team.cluster())
    assert ("PUT", "/databases/db-1/autoscale", provision.AUTOSCALE) in team.calls
    assert (
        "PUT",
        "/databases/db-1/resize",
        {"size": "db-s-1vcpu-2gb", "num_nodes": 2},
    ) in team.calls
    provision.use_environment("staging")
    staging_calls = ProductionTeam()
    monkeypatch.setattr(provision, "call", staging_calls)
    with pytest.raises(SystemExit, match="production setting"):
        provision.configure_database({**team.cluster(), "size": "db-s-1vcpu-1gb"})
    assert not [c for c in staging_calls.calls if c[1].endswith("/autoscale")]


# --- waiting for, and rolling back, a deployment --------------------------------------------


def deployment(dep_id: str, phase: str, commit: str = COMMIT, digest: str = DIGEST) -> Any:
    spec = {
        "services": [{"name": "api", "image": {"digest": digest}}],
        "workers": [{"name": "worker", "image": {"digest": digest}}],
        "jobs": [{"name": "migrate", "image": {"digest": digest}}],
        "static_sites": [{"name": "site", "git": {"branch": f"production/{commit}"}}],
    }
    return {"id": dep_id, "phase": phase, "spec": spec}


def test_waiting_ignores_the_deployment_that_was_live_before(
    production: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = ProductionTeam()
    polls = iter(
        [
            [deployment("old", "ACTIVE")],
            [deployment("new", "BUILDING"), deployment("old", "ACTIVE")],
            [deployment("new", "ACTIVE"), deployment("old", "SUPERSEDED")],
        ]
    )
    monkeypatch.setattr(provision, "deployments", lambda app_id: next(polls))
    monkeypatch.setattr(provision, "call", team)
    assert provision.wait_for_deployment("app-1", "old", sleep=lambda s: None) == "new"


def test_a_failed_deployment_fails_the_wait(
    production: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provision, "deployments", lambda app_id: [deployment("new", "ERROR")])
    with pytest.raises(SystemExit, match="ERROR"):
        provision.wait_for_deployment("app-1", "old", sleep=lambda s: None)


def test_an_unchanged_spec_gets_one_explicit_deployment(
    production: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = ProductionTeam()
    monkeypatch.setattr(provision, "call", team)
    monkeypatch.setattr(provision, "deployments", lambda app_id: [deployment("old", "ACTIVE")])
    with pytest.raises(SystemExit, match="no live deployment"):
        provision.wait_for_deployment("app-1", "old", minutes=5, sleep=lambda s: None)
    started = [c for c in team.calls if c[:2] == ("POST", "/apps/app-1/deployments")]
    assert started == [("POST", "/apps/app-1/deployments", {"force_build": True})]


def test_the_wait_checks_the_live_spec_names_the_release(
    production: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "env"
    monkeypatch.setenv("GITHUB_ENV", str(out))
    monkeypatch.setattr(provision, "wait_for_deployment", lambda *a, **k: "new")
    app = {
        **deployment("app-1", "ACTIVE"),
        "default_ingress": "https://prod-abc.ondigitalocean.app",
    }
    monkeypatch.setattr(provision, "call", lambda m, p, b=None: {"app": app})
    provision.wait_and_report("app-1", "old", COMMIT)
    assert out.read_text() == "DEFAULT_URL=https://prod-abc.ondigitalocean.app\n"
    with pytest.raises(SystemExit, match="expected release"):
        provision.wait_and_report("app-1", "old", OLD_COMMIT)


def live_app() -> dict[str, Any]:
    return {**deployment("app-1", "ACTIVE"), "active_deployment": {"id": "d3"}}


def test_rollback_goes_to_the_previous_release_and_checks_app_platform_accepts_it(
    production: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = ProductionTeam()
    team.deployments = [
        deployment("d4", "ERROR", "e" * 40),  # a failed later attempt is never a target
        deployment("d3", "ACTIVE"),
        deployment("d2", "SUPERSEDED"),  # the same release redeployed
        deployment("d1", "SUPERSEDED", OLD_COMMIT, OLD_DIGEST),
    ]
    monkeypatch.setattr(provision, "call", team)
    plan = provision.rollback_plan(live_app(), None)
    assert plan == {
        "TARGET_DEPLOYMENT": "d1",
        "TARGET_COMMIT": OLD_COMMIT,
        "TARGET_DIGEST": OLD_DIGEST,
        "CURRENT_COMMIT": COMMIT,
    }
    assert ("POST", "/apps/app-1/rollback/validate", {"deployment_id": "d1", "skip_pin": True}) in (
        team.calls
    )
    provision.rollback(live_app(), "d1")
    assert ("POST", "/apps/app-1/rollback", {"deployment_id": "d1", "skip_pin": True}) in team.calls


def test_rollback_is_refused_when_nothing_earlier_qualifies(
    production: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = ProductionTeam()
    team.deployments = [deployment("d3", "ACTIVE"), deployment("d1", "SUPERSEDED", OLD_COMMIT)]
    team.valid = False
    monkeypatch.setattr(provision, "call", team)
    with pytest.raises(SystemExit, match="no earlier deployment"):
        provision.rollback_plan(live_app(), None)
    team.deployments = [deployment("d3", "ACTIVE"), deployment("d2", "SUPERSEDED")]
    team.valid = True
    with pytest.raises(SystemExit, match="no other pinned release"):
        provision.rollback_plan(live_app(), "d2")


def test_a_failed_deployment_is_explained_through_files_not_the_log(
    production: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    failed = deployment("new", "ERROR")
    failed["progress"] = {
        "steps": [
            {
                "name": "deploy",
                "status": "ERROR",
                "steps": [
                    {"name": "migrate", "status": "ERROR", "reason": {"code": "JobFailed"}},
                    {"name": "build", "status": "SUCCESS"},
                ],
            }
        ]
    }
    monkeypatch.setattr(provision, "deployments", lambda app_id: [failed])
    monkeypatch.setattr(
        provision, "call", lambda m, p, b=None: {"historic_urls": ["https://logs.example/x"]}
    )

    class Body:
        status = 200

        def read(self) -> bytes:
            return b"secret app output"

        def __enter__(self) -> Body:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

    monkeypatch.setattr(provision.urllib.request, "urlopen", lambda url, timeout: Body())
    provision.explain("app-1", "old", tmp_path)
    printed = capsys.readouterr().out
    assert "migrate: ERROR JobFailed" in printed
    assert "build" not in printed
    assert "secret app output" not in printed
    assert (tmp_path / "production-run.txt").read_bytes() == b"secret app output"


# --- one AWS account per environment ------------------------------------------------------


class NoSuchEntity(Exception):  # noqa: N818 - boto3's name
    pass


class FakeIAM:
    exceptions = type("E", (), {"NoSuchEntityException": NoSuchEntity})

    def __init__(self, roles: set[str]) -> None:
        self.roles = roles

    def get_role(self, RoleName: str) -> dict[str, Any]:  # noqa: N803 - boto3's name
        if RoleName not in self.roles:
            raise NoSuchEntity
        return {"Role": {"Arn": f"arn:aws:iam::111122223333:role/{RoleName}"}}


@pytest.mark.parametrize(("env", "other"), [("staging", "production"), ("production", "staging")])
def test_bootstrap_refuses_the_other_environments_account(env: str, other: str) -> None:
    bootstrap.use_environment(env)
    try:
        with pytest.raises(SystemExit, match="needs its own AWS account"):
            bootstrap.refuse_shared_account(FakeIAM({bootstrap.NAMES[other].role}))
        bootstrap.refuse_shared_account(FakeIAM({bootstrap.NAMES[env].role}))
    finally:
        bootstrap.use_environment("staging")


def test_production_bootstrap_uses_production_names_everywhere() -> None:
    bootstrap.use_environment("production")
    try:
        trust = json.dumps(
            bootstrap.broker_trust_policy("111122223333", user=False, anchor_arns=["arn:a"])
        )
        assert "cloudoptics-production-broker" in trust  # the certificate's CN
        assert "staging" not in trust
        assert bootstrap.ROLE == "CloudopticsProductionBroker"
        assert bootstrap.KMS_ALIAS == "alias/cloudoptics-production-secrets"
        assert {"Key": "env", "Value": "production"} in bootstrap.TAGS
        policy = json.dumps(bootstrap.user_permissions("111122223333"))
        assert policy.endswith('role/CloudopticsProductionBroker"}]}')
    finally:
        bootstrap.use_environment("staging")
    assert bootstrap.ROLE == "CloudopticsBroker"


def test_bootstrap_masks_the_account_id_in_the_public_log(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    class StopError(Exception):
        pass

    class Session:
        def __init__(self, region_name: str) -> None:
            pass

        def client(self, name: str) -> Any:
            if name == "sts":
                return type(
                    "STS", (), {"get_caller_identity": lambda self: {"Account": "111122223333"}}
                )()
            raise StopError

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(bootstrap.boto3, "Session", Session)
    with pytest.raises(StopError):
        bootstrap.main()
    printed = capsys.readouterr().out.splitlines()
    assert printed[0] == "::add-mask::111122223333"
    assert printed[1] == "AWS account ending 3333, setting up staging"


# --- the broker check (infra/aws/check_broker.py) -------------------------------------------

check_broker = load("check_broker_prod", INFRA / "aws" / "check_broker.py")


class FakeBroker:
    """A SessionFactory whose broker session answers as ``arn``; ``fail`` calls fail first."""

    def __init__(self, arn: str, fail: int = 0, kms_ok: bool = True) -> None:
        self.arn, self.fail, self.kms_ok = arn, fail, kms_ok
        self.contexts: list[dict[str, str]] = []

    def broker_session(self) -> Any:
        broker = self

        class STS:
            def get_caller_identity(self) -> dict[str, str]:
                if broker.fail:
                    broker.fail -= 1
                    raise RuntimeError("InvalidClientTokenId")
                return {"Arn": broker.arn}

        return type("S", (), {"client": lambda self, name, region_name: STS()})()

    def broker_client(self, service: str, region: str) -> Any:
        broker = self

        class KMS:
            def generate_data_key(self, KeyId: str, KeySpec: str, EncryptionContext: Any) -> Any:  # noqa: N803
                broker.contexts.append(EncryptionContext)
                return {"CiphertextBlob": b"c", "Plaintext": b"k"}

            def decrypt(self, CiphertextBlob: bytes, EncryptionContext: Any) -> Any:  # noqa: N803
                return {"Plaintext": b"k" if broker.kms_ok else b"x"}

        return KMS()


PROD_ARN = "arn:aws:sts::111122223333:assumed-role/CloudopticsProductionBroker/cloudoptics-broker"


def test_the_broker_check_passes_for_production_s_role_and_key() -> None:
    broker = FakeBroker(PROD_ARN, fail=2)
    passed = check_broker.check("production", broker, "key-1", sleep=lambda s: None)
    assert passed == [
        "the credentials become CloudopticsProductionBroker",
        "the broker makes and opens a tenant data key with the secrets key",
    ]
    assert broker.contexts[0]["purpose"] == "connection-secret"
    assert broker.contexts[0]["tenant_id"]


@pytest.mark.parametrize(
    ("arn", "kms_ok", "message"),
    [
        (PROD_ARN.replace("ProductionBroker", "Broker"), True, "became CloudopticsBroker"),
        ("arn:aws:iam::111122223333:user/someone", True, "became no role"),
        (PROD_ARN, False, "KMS data key"),
    ],
)
def test_the_broker_check_fails_for_another_role_or_a_broken_key(
    arn: str, kms_ok: bool, message: str
) -> None:
    with pytest.raises(SystemExit, match=message):
        check_broker.check(
            "production", FakeBroker(arn, kms_ok=kms_ok), "key-1", sleep=lambda s: None
        )


def test_the_broker_check_gives_up_without_printing_the_error() -> None:
    with pytest.raises(SystemExit) as exc:
        check_broker.check("production", FakeBroker(PROD_ARN, fail=99), "", sleep=lambda s: None)
    assert str(exc.value) == "broker check failed: becoming the broker role: RuntimeError"


def test_the_broker_check_builds_the_app_s_own_session_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLOUDOPTICS_AWS_BROKER_ROLE_ARN", raising=False)
    with pytest.raises(SystemExit, match=r"run bootstrap\.py first"):
        check_broker.session_factory()
    monkeypatch.setenv("CLOUDOPTICS_AWS_BROKER_ROLE_ARN", "arn:aws:iam::1:role/R")
    monkeypatch.setenv("CLOUDOPTICS_BROKER_CREDENTIALS", "default_chain")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    factory = check_broker.session_factory()
    assert factory._broker_role_arn == "arn:aws:iam::1:role/R"
    assert factory._credentials is None


# --- customer roles trust only the matching environment's broker ----------------------------


def test_customer_templates_trust_the_one_principal_the_issuing_environment_names() -> None:
    """The templates take the broker's ARN as a parameter and trust exactly it: a stack made
    from production's wizard trusts production's broker only. Settings refuse the other
    environment's role (test_settings_guard.py), so production's wizard cannot name staging's."""
    templates = INFRA / "cloudformation"
    for name in (
        "billing-role.yaml",
        "resource-role.yaml",
        "resource-stackset.yaml",
        "cloudoptics-access.yaml",
    ):
        # The copy bootstrap.py uploads: the published one when there is one.
        source = templates / "published" / name
        text = (source if source.exists() else templates / name).read_text(encoding="utf-8")
        assert "CloudopticsBroker" not in text.replace("CloudopticsPrincipalArn", ""), name
        aws_principals = list(principals(yaml.load(text, Loader=CfnLoader)))  # noqa: S506 - SafeLoader subclass
        # The StackSet passes the parameter on to resource-role.yaml in each member account.
        assert aws_principals or "ParameterValue: !Ref CloudopticsPrincipalArn" in text, name
        assert all(p == {"Ref": "CloudopticsPrincipalArn"} for p in aws_principals), name


def principals(node: Any) -> Any:
    """Every ``Principal: {AWS: ...}`` in a template."""
    if isinstance(node, dict):
        principal = node.get("Principal")
        if isinstance(principal, dict) and "AWS" in principal:
            yield principal["AWS"]
        for value in node.values():
            yield from principals(value)
    elif isinstance(node, list):
        for value in node:
            yield from principals(value)


# --- the deployer role: exactly what bootstrap needs -----------------------------------------

DEPLOYER = INFRA / "aws" / "production-deployer.yaml"
#: boto3 call -> the IAM actions it needs (AWS Service Authorization Reference, read 25 Dec
#: 2026: CreateProfile/UpdateProfile/EnableProfile also need iam:PassRole; creating with tags
#: needs the service's TagResource/TagRole/TagUser; HeadBucket is s3:ListBucket).
EXTRA_ACTIONS = {
    "s3.head_bucket": ["s3:ListBucket"],
    "s3.put_public_access_block": ["s3:PutBucketPublicAccessBlock"],
    "iam.create_role": ["iam:CreateRole", "iam:TagRole"],
    "iam.create_user": ["iam:CreateUser", "iam:TagUser"],
    "kms.create_key": ["kms:CreateKey", "kms:TagResource"],
    "ra.create_profile": [
        "rolesanywhere:CreateProfile",
        "rolesanywhere:TagResource",
        "iam:PassRole",
    ],
    "ra.update_profile": ["rolesanywhere:UpdateProfile", "iam:PassRole"],
    "ra.enable_profile": ["rolesanywhere:EnableProfile", "iam:PassRole"],
    "ra.create_trust_anchor": ["rolesanywhere:CreateTrustAnchor", "rolesanywhere:TagResource"],
}
PREFIX = {"iam": "iam", "s3": "s3", "kms": "kms", "ra": "rolesanywhere"}


class CfnLoader(yaml.SafeLoader):
    pass


def _tag(loader: yaml.Loader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node)}
    return {suffix: loader.construct_mapping(node)}  # type: ignore[arg-type]


CfnLoader.add_multi_constructor("!", _tag)


def deployer() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.load(DEPLOYER.read_text(encoding="utf-8"), Loader=CfnLoader)  # noqa: S506 - SafeLoader subclass
    return loaded


def statements() -> list[dict[str, Any]]:
    role = deployer()["Resources"]["DeployerRole"]["Properties"]
    found: list[dict[str, Any]] = role["Policies"][0]["PolicyDocument"]["Statement"]
    return found


def bootstrap_calls() -> set[str]:
    source = (INFRA / "aws" / "bootstrap.py").read_text(encoding="utf-8")
    calls = set(re.findall(r"\b(iam|s3|kms|ra)\.([a-z_]+)\(", source))
    calls |= {("ra", p) for p in re.findall(r'ra\.get_paginator\("([a-z_]+)"\)', source)}
    return {f"{svc}.{op}" for svc, op in calls if op != "get_paginator"}


def needed_actions(call: str) -> list[str]:
    if call in EXTRA_ACTIONS:
        return EXTRA_ACTIONS[call]
    svc, op = call.split(".")
    return [f"{PREFIX[svc]}:{''.join(w.capitalize() for w in op.split('_'))}"]


def test_the_deployer_may_make_every_call_bootstrap_makes() -> None:
    granted = {
        a
        for s in statements()
        for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    }
    calls = bootstrap_calls()
    assert len(calls) >= 30  # the regex still finds them
    missing = {a for c in sorted(calls) for a in needed_actions(c) if a not in granted}
    assert not missing, f"production-deployer.yaml lacks {sorted(missing)}"
    assert all(s["Effect"] == "Allow" for s in statements())
    assert not [a for a in granted if a.endswith(":*") or a == "*"]


def test_the_deployer_names_production_s_resources_only() -> None:
    prod = bootstrap.NAMES["production"]
    text = json.dumps(statements())
    assert f"role/{prod.role}" in text and f"user/{prod.user}" in text
    assert prod.kms_alias in text
    staging = [s for s in statements() if 'role/CloudopticsBroker"' in json.dumps(s)]
    assert [s["Action"] for s in staging] == ["iam:GetRole"]  # only to refuse its account
    assert "cloudoptics-staging" not in text
    passrole = [s for s in statements() if s["Action"] == "iam:PassRole"]
    assert passrole and passrole[0]["Condition"] == {
        "StringEquals": {"iam:PassedToService": "rolesanywhere.amazonaws.com"}
    }


def test_only_the_production_environment_of_this_repository_becomes_the_deployer() -> None:
    template = deployer()
    assert template["Parameters"]["GitHubRepository"]["Default"] == REPO
    trust = template["Resources"]["DeployerRole"]["Properties"]["AssumeRolePolicyDocument"]
    (statement,) = trust["Statement"]
    assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert statement["Condition"] == {
        "StringEquals": {
            "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
            "token.actions.githubusercontent.com:sub": {
                "Sub": "repo:${GitHubRepository}:environment:production"
            },
        }
    }


def test_the_deployer_template_passes_cfn_lint() -> None:
    from cfnlint.api import ManualArgs, lint_file

    matches = lint_file(DEPLOYER, config=ManualArgs(regions=["eu-west-2"]))
    assert not matches, "\n".join(str(m) for m in matches)


# --- GitHub: secrets, branches, triggers, signatures ----------------------------------------

PRODUCTION_WORKFLOWS = ("production-setup.yml", "deploy-production.yml")
SECRET_OR_VAR = re.compile(r"\$\{\{[^}]*?\b(secrets|vars)\.([A-Za-z0-9_]+)")


def references(node: Any) -> set[str]:
    return {m.group(2) for m in SECRET_OR_VAR.finditer(json.dumps(node))}


def jobs_of_all_workflows() -> list[tuple[str, str, dict[str, Any]]]:
    found = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        for name, job in (yaml_file(path).get("jobs") or {}).items():
            found.append((path.name, name, job))
    return found


def environment(job: dict[str, Any]) -> str | None:
    env = job.get("environment")
    return env.get("name") if isinstance(env, dict) else env


def test_production_jobs_read_only_production_secrets_and_variables() -> None:
    """An environment secret only wins over a repository secret of the SAME name, so a
    production job reading DIGITALOCEAN_TOKEN would get staging's when production's is
    missing. Production's names all start PRODUCTION_ and live in the production environment."""
    production_jobs = [
        (w, n, j) for w, n, j in jobs_of_all_workflows() if environment(j) == "production"
    ]
    assert {(w, n) for w, n, _ in production_jobs} == {
        ("deploy-production.yml", "promote"),
        ("deploy-production.yml", "rollback"),
        ("production-setup.yml", "setup"),
        ("restore-test.yml", "restore-production"),
    }
    for wf, name, job in production_jobs:
        refs = references(job)
        assert refs, (wf, name)
        assert all(r.startswith("PRODUCTION_") for r in refs), (wf, name, refs)


def test_no_other_job_reads_a_production_secret() -> None:
    for wf, name, job in jobs_of_all_workflows():
        if environment(job) != "production":
            assert not [r for r in references(job) if r.startswith("PRODUCTION_")], (wf, name)
    for wf in PRODUCTION_WORKFLOWS:
        top = {k: v for k, v in workflow(wf).items() if k != "jobs"}
        assert not references(top), wf  # nothing at workflow level, outside the environment


@pytest.mark.parametrize("name", PRODUCTION_WORKFLOWS)
def test_production_workflows_run_only_by_hand_from_main_one_at_a_time(name: str) -> None:
    wf = workflow(name)
    assert set(triggers(wf)) == {"workflow_dispatch"}, "never on push, merge or schedule"
    assert wf["concurrency"] == {"group": "production", "cancel-in-progress": False}
    for job_name, job in wf["jobs"].items():
        assert "github.ref == 'refs/heads/main'" in job["if"], job_name
    restore = workflow("restore-test.yml")["jobs"]["restore-production"]
    assert "github.ref == 'refs/heads/main'" in restore["if"]


def steps_running(job: dict[str, Any], needle: str) -> list[int]:
    return [i for i, s in enumerate(job["steps"]) if needle in str(s.get("run", ""))]


def test_deploy_production_promotes_only_a_cosign_verified_digest() -> None:
    wf = workflow("deploy-production.yml")
    assert wf["env"]["IDENTITY"] == SIGNER
    assert set(triggers(wf)["workflow_dispatch"]["inputs"]) == {"action", "commit", "deployment"}
    release, promote = wf["jobs"]["release"], wf["jobs"]["promote"]
    assert "environment" not in release  # no secret before the approval
    (verify,) = [s for s in release["steps"] if "production-release.sh" in str(s.get("run", ""))]
    assert release["outputs"]["digest"] == f"${{{{ steps.{verify['id']}.outputs.digest }}}}"
    assert promote["needs"] == "release"
    assert promote["env"]["RELEASE_DIGEST"] == "${{ needs.release.outputs.digest }}"
    deploy = steps_running(promote, "provision.py app")
    again = steps_running(promote, "production-release.sh")
    assert len(deploy) == 1 and again and again[0] < deploy[0]
    assert "digest=$RELEASE_DIGEST" in promote["steps"][again[0]]["run"]
    assert environment(promote) == "production"


def test_the_release_script_takes_the_digest_from_cosign_s_verification() -> None:
    script = RELEASE_SCRIPT.read_text(encoding="utf-8")
    assert re.search(
        r'digest=\$\(cosign verify "\$IMAGE:sha-\$build" --certificate-identity "\$IDENTITY" \\\n'
        r'\s+--certificate-oidc-issuer "\$issuer" \| '
        r'jq -r \'\.\[0\]\.critical\.image\."docker-manifest-digest"\'\)',
        script,
    )
    assert f"issuer={ISSUER}\n" in script
    assert "set -euo pipefail" in script


def test_production_setup_verifies_the_release_it_runs() -> None:
    job = workflow("production-setup.yml")["jobs"]["setup"]
    assert job["env"]["IDENTITY"] == SIGNER
    (release,) = [s for s in job["steps"] if s.get("id") == "release"]
    assert "scripts/production-release.sh" in release["run"]
    assert 'cosign verify "$IMAGE@$digest" --certificate-identity "$IDENTITY"' in release["run"]
    app = steps_running(job, "provision.py app")[0]
    assert job["steps"].index(release) < app
    assert job["steps"][app]["env"]["RELEASE_DIGEST"] == "${{ steps.release.outputs.digest }}"
    broker = steps_running(job, "check_broker.py")
    assert broker and broker[0] < app  # credentials proven before the app gets them
    assert job["permissions"] == {"contents": "write", "id-token": "write"}


def test_rollback_refuses_a_release_whose_successor_migrated_the_database() -> None:
    job = workflow("deploy-production.yml")["jobs"]["rollback"]
    check = steps_running(job, "apps/api/migrations/versions")
    act = steps_running(job, "provision.py rollback\n") or steps_running(
        job, "provision.py rollback"
    )
    roll = [i for i in act if "rollback-plan" not in job["steps"][i]["run"]]
    assert check and roll and check[0] < roll[0]
    assert "exit 1" in job["steps"][check[0]]["run"]


def test_staging_workflows_are_unchanged_in_what_they_read() -> None:
    """Staging's workflows keep their existing secret names and environment."""
    staging = workflow("deploy-staging.yml")
    assert environment(staging["jobs"]["deploy"]) == "staging"
    assert "DIGITALOCEAN_TOKEN" in references(staging)
    assert environment(workflow("restore-test.yml")["jobs"]["restore"]) == "staging"


# --- the release script, run against fake tools ---------------------------------------------

FAKES = {
    "curl": "#!/usr/bin/env bash\nprintf '%s' \"$FAKE_HEALTHZ\"\n",
    "git": (
        "#!/usr/bin/env bash\n"
        '[ "$1 $2" = "merge-base --is-ancestor" ] || exit 2\n'
        '[ "$FAKE_ON_MAIN" = yes ]\n'
    ),
    "cosign": (
        "#!/usr/bin/env bash\n"
        'echo "$@" >> "$FAKE_LOG"\n'
        '[ "$FAKE_SIGNED" = yes ] || exit 1\n'
        'printf \'[{"critical":{"image":{"docker-manifest-digest":"%s"}}}]\' "$FAKE_DIGEST"\n'
    ),
}


@pytest.fixture
def fake_tools(tmp_path: Path) -> Any:
    bash = shutil.which("bash")
    if not bash or not shutil.which("jq"):
        pytest.skip("needs bash and jq (CI has both)")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in FAKES.items():
        path = bin_dir / name
        path.write_text(body, newline="\n")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def run(**env: str) -> subprocess.CompletedProcess[str]:
        out = tmp_path / "out"
        out.write_text("")
        full = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "STAGING_URL": "https://staging.example",
            "IMAGE": "ghcr.io/owner/cloudoptics-api",
            "IDENTITY": "https://github.com/owner/repo/.github/workflows/container.yml@refs/heads/main",
            "GITHUB_OUTPUT": str(out),
            "FAKE_LOG": str(tmp_path / "cosign.log"),
            "FAKE_HEALTHZ": json.dumps({"status": "ok", "build": COMMIT}),
            "FAKE_ON_MAIN": "yes",
            "FAKE_SIGNED": "yes",
            "FAKE_DIGEST": DIGEST,
            **env,
        }
        full.pop("EXPECTED_COMMIT", None) if "EXPECTED_COMMIT" not in env else None
        result = subprocess.run(  # noqa: S603 - our script, fake tools
            [bash, str(RELEASE_SCRIPT)], env=full, capture_output=True, text=True, check=False
        )
        result.stdout += out.read_text()
        return result

    return run


def test_the_release_is_what_staging_runs_signed(fake_tools: Any, tmp_path: Path) -> None:
    result = fake_tools()
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"commit={COMMIT}\ndigest={DIGEST}\n" in result.stdout
    logged = (tmp_path / "cosign.log").read_text()
    assert f"verify ghcr.io/owner/cloudoptics-api:sha-{COMMIT} --certificate-identity" in logged
    assert f"--certificate-oidc-issuer {ISSUER}" in logged


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"FAKE_HEALTHZ": '{"status": "ok", "build": null}'}, "reports no build commit"),
        ({"EXPECTED_COMMIT": OLD_COMMIT}, "not the requested"),
        ({"FAKE_ON_MAIN": "no"}, "is not on main"),
        ({"FAKE_SIGNED": "no"}, ""),
        ({"FAKE_DIGEST": "main"}, "no verified digest"),
    ],
)
def test_the_release_script_refuses(fake_tools: Any, env: dict[str, str], message: str) -> None:
    result = fake_tools(**env)
    assert result.returncode != 0
    assert message in result.stdout
    assert "digest=" not in result.stdout


# --- the build stamp ------------------------------------------------------------------------


def test_every_image_carries_the_commit_it_was_built_from() -> None:
    dockerfile = (ROOT / "apps" / "api" / "Dockerfile").read_text(encoding="utf-8")
    final_stage = dockerfile.rsplit("\nFROM ", 1)[1]
    assert 'ARG CLOUDOPTICS_BUILD_SHA=""' in final_stage
    assert "ENV CLOUDOPTICS_BUILD_SHA=$CLOUDOPTICS_BUILD_SHA" in final_stage
    build = [
        s for s in workflow("container.yml")["jobs"]["image"]["steps"] if s.get("id") == "build"
    ]
    assert build[0]["with"]["build-args"] == "CLOUDOPTICS_BUILD_SHA=${{ github.sha }}"


def test_python_is_new_enough_for_this_module() -> None:
    assert sys.version_info >= (3, 13)
