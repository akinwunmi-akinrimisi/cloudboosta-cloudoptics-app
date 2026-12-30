"""Production is a separate environment (ADR-036, docs/11g RB-25), and stays one.

CI fails when production and staging would share a name, a database, a DigitalOcean team, an
AWS account, a broker role or a secret source; when production's app spec drifts from
staging's in anything but the lines ADR-036 allows; when a production workflow could run on a
push, from another branch, or without verifying the image's signature; and when the checks the
workflows run before changing production stop refusing what they must refuse. The workflow
steps and their scripts run here against fake tools and a real git history. No DigitalOcean,
AWS or GitHub call is made: the API clients are fakes.
"""

from __future__ import annotations

import copy
import importlib.util
import io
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
from botocore.exceptions import ClientError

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

    def __init__(
        self, apps: list[str], clusters: list[str], tags: dict[str, list[str]] | None = None
    ) -> None:
        self.apps = apps
        self.clusters = clusters
        self.tags = tags or {}
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        self.calls.append((method, path, body))
        if path.startswith("/apps?"):
            return {"apps": [{"id": f"id-{n}", "spec": {"name": n}} for n in self.apps]}
        if path == "/databases":
            return {
                "databases": [
                    {"id": f"db-{n}", "name": n, "tags": self.tags.get(n, [])}
                    for n in self.clusters
                ]
            }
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


@pytest.mark.parametrize("env", ["staging", "production"])
def test_anything_named_or_tagged_for_the_other_environment_is_refused(
    env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    provision.use_environment(env)
    try:
        other = provision.other_environments()[0]
        for apps, clusters, tags in (
            ([], [f"{other.db_cluster}-restore-test-202612260600"], {}),
            ([f"{other.app_name}-trial"], [], {}),
            ([], ["pg-renamed"], {"pg-renamed": ["cloudoptics", other.name]}),
        ):
            monkeypatch.setattr(provision, "call", FakeDO(apps, clusters, tags))
            with pytest.raises(SystemExit, match="separate DigitalOcean teams"):
                provision.refuse_shared_team()
        own = provision.ENVIRONMENTS[env]
        mine = [own.db_cluster, f"{own.db_cluster}-restore-test-202612260600"]
        tags = {own.db_cluster: ["cloudoptics", env], mine[1]: ["cloudoptics", "restore-test"]}
        monkeypatch.setattr(provision, "call", FakeDO([own.app_name], mine, tags))
        provision.refuse_shared_team()  # its own team and restore test: fine
    finally:
        provision.use_environment("staging")


class Body:
    """An HTTP response body (urllib)."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def read(self) -> bytes:
        return self.data

    def __enter__(self) -> Body:
        return self

    def __exit__(self, *a: Any) -> None:
        return None


@pytest.mark.parametrize("denied", ["/apps", "/databases"])
def test_a_list_the_token_may_not_read_refuses_instead_of_counting_as_empty(
    denied: str, production: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 403 (a token without app:read or database:read) proves nothing about the team."""

    def urlopen(req: Any, timeout: int) -> Body:
        if req.full_url.removeprefix(provision.API).startswith(denied):
            raise provision.urllib.error.HTTPError(
                req.full_url,
                403,
                "Forbidden",
                {},  # type: ignore[arg-type]
                io.BytesIO(b'{"id":"forbidden"}'),
            )
        return Body(b'{"apps": [], "databases": []}')

    monkeypatch.setenv("DIGITALOCEAN_TOKEN", "test-token")
    monkeypatch.setattr(provision.urllib.request, "urlopen", urlopen)
    with pytest.raises(SystemExit, match="failed: 403"):
        provision.refuse_shared_team()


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
    with pytest.raises(SystemExit, match="one of staging's hosts"):
        provision.public_host()


def test_production_refuses_a_host_staging_keeps_as_an_alias(
    production: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Domain option A (RB-25 step 1): staging moves to its own host and keeps the old one as
    an alias until just before production is created, so the old one is never dark for long;
    production can take it only once staging's spec no longer claims it."""
    spec = yaml_file(STAGING_SPEC)
    spec["domains"] = [
        {"domain": "staging.cloudoptics.example.com", "type": "PRIMARY"},
        {"domain": "cloudoptics.example.com", "type": "ALIAS"},
    ]
    moved = tmp_path / "app.yaml"
    moved.write_text(yaml.safe_dump(spec), encoding="utf-8")
    staging = provision.ENVIRONMENTS["staging"]._replace(spec=moved)
    monkeypatch.setitem(provision.ENVIRONMENTS, "staging", staging)
    monkeypatch.setenv("PUBLIC_HOST", "cloudoptics.example.com")
    with pytest.raises(SystemExit, match="one of staging's hosts"):
        provision.public_host()
    spec["domains"] = spec["domains"][:1]  # the alias dropped from staging's spec
    moved.write_text(yaml.safe_dump(spec), encoding="utf-8")
    assert provision.public_host() == "cloudoptics.example.com"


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
    provision.wait_and_report("app-1", "old", COMMIT, DIGEST)
    assert out.read_text() == "DEFAULT_URL=https://prod-abc.ondigitalocean.app\n"
    for commit, digest in ((OLD_COMMIT, DIGEST), (COMMIT, OLD_DIGEST)):
        with pytest.raises(SystemExit, match="expected release"):
            provision.wait_and_report("app-1", "old", commit, digest)


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"RELEASE_COMMIT": COMMIT, "RELEASE_DIGEST": DIGEST}, (COMMIT, DIGEST)),
        # After a rollback: the target release, which `rollback` wrote to GITHUB_ENV.
        (
            {"EXPECTED_COMMIT": OLD_COMMIT, "EXPECTED_DIGEST": OLD_DIGEST, "RELEASE_COMMIT": ""},
            (OLD_COMMIT, OLD_DIGEST),
        ),
    ],
)
def test_the_wait_command_expects_the_release_or_the_rollback_target(
    production: Any, monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: Any
) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(provision, "wait_and_report", lambda *a: seen.append(a))
    monkeypatch.setenv("APP_ID", "app-1")
    monkeypatch.setenv("PREVIOUS_DEPLOYMENT", "old")
    for key in ("EXPECTED_COMMIT", "EXPECTED_DIGEST", "RELEASE_COMMIT", "RELEASE_DIGEST"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    provision.main(["provision.py", "wait"])
    assert seen == [("app-1", "old", *expected)]


def test_a_rollback_hands_its_target_release_to_the_wait(
    production: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    team = ProductionTeam()
    team.deployments = [
        deployment("d3", "ACTIVE"),
        deployment("d1", "SUPERSEDED", OLD_COMMIT, OLD_DIGEST),
    ]
    monkeypatch.setattr(provision, "call", team)
    monkeypatch.setattr(provision, "find_app", lambda: live_app())
    monkeypatch.setenv("TARGET_DEPLOYMENT", "d1")
    out = tmp_path / "env"
    monkeypatch.setenv("GITHUB_ENV", str(out))
    provision.main(["provision.py", "rollback"])
    assert out.read_text().splitlines()[1:] == [
        f"EXPECTED_COMMIT={OLD_COMMIT}",
        f"EXPECTED_DIGEST={OLD_DIGEST}",
    ]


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


def denied(operation: str) -> ClientError:
    return ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, operation)


class FakeIAM:
    exceptions = type("E", (), {"NoSuchEntityException": NoSuchEntity})

    def __init__(self, roles: set[str], deny: bool = False) -> None:
        self.roles = roles
        self.deny = deny

    def get_role(self, RoleName: str) -> dict[str, Any]:  # noqa: N803 - boto3's name
        if self.deny:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetRole")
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


@pytest.mark.parametrize("env", ["staging", "production"])
def test_bootstrap_refuses_when_it_cannot_tell_whether_the_account_is_shared(env: str) -> None:
    """AccessDenied on the other environment's role proves nothing: refuse, never go on."""
    bootstrap.use_environment(env)
    try:
        with pytest.raises(SystemExit, match=r"cannot tell .*\(AccessDenied\)"):
            bootstrap.refuse_shared_account(FakeIAM(set(), deny=True))
    finally:
        bootstrap.use_environment("staging")


class NotFound(Exception):  # noqa: N818 - boto3's name
    pass


class FakeKMS:
    """KMS whose tag-based permission on a key starts to count after ``lag`` refusals."""

    exceptions = type("E", (), {"NotFoundException": NotFound})

    def __init__(self, exists: bool, lag: int) -> None:
        self.exists, self.lag = exists, lag
        self.calls: list[str] = []

    def describe_key(self, KeyId: str) -> Any:  # noqa: N803 - boto3's name
        self.calls.append("describe_key")
        if not self.exists:
            raise NotFound
        return {"KeyMetadata": {"Arn": "arn:aws:kms:eu-west-2:111122223333:key/old"}}

    def put_key_policy(self, **kwargs: Any) -> None:
        self.calls.append("put_key_policy")

    def create_key(self, **kwargs: Any) -> Any:
        self.calls.append("create_key")
        self.created = kwargs
        return {"KeyMetadata": {"Arn": "arn:aws:kms:eu-west-2:111122223333:key/new"}}

    def create_alias(self, **kwargs: Any) -> None:
        self.calls.append("create_alias")

    def enable_key_rotation(self, KeyId: str) -> None:  # noqa: N803 - boto3's name
        self.calls.append("enable_key_rotation")
        if self.lag:
            self.lag -= 1
            raise denied("EnableKeyRotation")


def test_bootstrap_creates_only_the_kind_of_key_the_deployer_may_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every CreateKey condition of the deployer is a parameter bootstrap sends, with the
    same value (none is left to a default)."""
    monkeypatch.setattr(bootstrap.time, "sleep", lambda s: None)
    kms = FakeKMS(exists=False, lag=0)
    bootstrap.ensure_kms_key(kms, "111122223333", "arn:role")
    (create,) = [st for st in statements() if st["Sid"] == "SecretsKeyCreate"]
    sent = {
        "kms:KeySpec": kms.created["KeySpec"],
        "kms:KeyUsage": kms.created["KeyUsage"],
        "kms:KeyOrigin": kms.created["Origin"],
    }
    assert sent == create["Condition"]["StringEquals"] == KEY_KIND


def test_a_new_key_s_tags_are_waited_for_and_an_old_key_s_refusal_is_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production's deployer may turn on a key's rotation only by its env=production tag,
    which KMS applies to authorization within minutes: a key made this run is retried, an
    existing key's AccessDenied is a real refusal."""
    monkeypatch.setattr(bootstrap.time, "sleep", lambda s: None)
    new = FakeKMS(exists=False, lag=3)
    assert bootstrap.ensure_kms_key(new, "111122223333", "arn:role").endswith("key/new")
    assert new.calls == ["describe_key", "create_key", "create_alias", *["enable_key_rotation"] * 4]
    old = FakeKMS(exists=True, lag=1)
    with pytest.raises(ClientError):
        bootstrap.ensure_kms_key(old, "111122223333", "arn:role")
    assert old.calls == ["describe_key", "put_key_policy", "enable_key_rotation"]


def test_a_new_trust_anchor_s_tags_are_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bootstrap.time, "sleep", lambda s: None)

    class RA:
        def __init__(self) -> None:
            self.lag, self.updates = 2, 0

        def update_trust_anchor(self, **kwargs: Any) -> None:
            self.updates += 1
            if self.lag:
                self.lag -= 1
                raise denied("UpdateTrustAnchor")

    anchor = {"trustAnchorId": "t1", "trustAnchorArn": "arn:t1", "name": "a", "enabled": True}
    from datetime import UTC, datetime

    ra = RA()
    bootstrap.rotate_certificate(ra, {**anchor, "created_now": True}, datetime.now(UTC), 1)
    assert ra.updates == 3
    with pytest.raises(ClientError):
        bootstrap.rotate_certificate(RA(), anchor, datetime.now(UTC), 1)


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
        trusts = list(principals(yaml.load(text, Loader=CfnLoader)))  # noqa: S506 - SafeLoader subclass
        # The StackSet passes the parameters on to resource-role.yaml in each member account.
        assert trusts or "ParameterValue: !Ref CloudopticsPrincipalArn" in text, name
        for statement in trusts:
            assert statement["Principal"]["AWS"] == {"Ref": "CloudopticsPrincipalArn"}, name
            # and only with the connection's External ID (confused deputy)
            assert statement["Condition"]["StringEquals"]["sts:ExternalId"] == {
                "Ref": "ExternalId"
            }, name


def principals(node: Any) -> Any:
    """Every statement with a ``Principal: {AWS: ...}`` in a template."""
    if isinstance(node, dict):
        principal = node.get("Principal")
        if isinstance(principal, dict) and "AWS" in principal:
            yield node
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
    "kms.create_key": ["kms:CreateKey", "kms:TagResource", "kms:PutKeyPolicy"],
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


#: The one kind of KMS key the deployer may create (KMS condition keys for CreateKey).
KEY_KIND = {
    "kms:KeySpec": "SYMMETRIC_DEFAULT",
    "kms:KeyUsage": "ENCRYPT_DECRYPT",
    "kms:KeyOrigin": "AWS_KMS",
}


def expected_deployer_policy() -> dict[str, tuple[list[str], list[str], Any]]:
    """Every statement of the deployer's policy, exactly: Sid -> (actions, resources,
    condition). Names come from bootstrap.NAMES["production"]; a wider resource, another
    action or a dropped condition fails the test below."""
    prod, staging = bootstrap.NAMES["production"], bootstrap.NAMES["staging"]
    iam = "arn:${AWS::Partition}:iam::${AWS::AccountId}"
    kms = "arn:${AWS::Partition}:kms:${AWS::Region}:${AWS::AccountId}"
    ra = "arn:${AWS::Partition}:rolesanywhere:${AWS::Region}:${AWS::AccountId}"
    bucket = "arn:${AWS::Partition}:s3:::cloudoptics-public-${AWS::AccountId}"
    tagged = {
        "StringEquals": {"aws:ResourceTag/app": "cloudoptics", "aws:ResourceTag/env": "production"}
    }
    ra_resources = [f"{ra}:trust-anchor/*", f"{ra}:profile/*"]
    return {
        "TemplateBucket": (
            [
                "s3:ListBucket",
                "s3:CreateBucket",
                "s3:PutBucketVersioning",
                "s3:PutBucketTagging",
                "s3:PutBucketPublicAccessBlock",
                "s3:PutBucketPolicy",
            ],
            [bucket],
            None,
        ),
        "TemplateObjects": (["s3:PutObject"], [f"{bucket}/cfn/*"], None),
        "BrokerRole": (
            [
                "iam:GetRole",
                "iam:CreateRole",
                "iam:TagRole",
                "iam:UpdateAssumeRolePolicy",
                "iam:PutRolePolicy",
            ],
            [f"{iam}:role/{prod.role}"],
            None,
        ),
        "PassBrokerRoleToRolesAnywhereOnly": (
            ["iam:PassRole"],
            [f"{iam}:role/{prod.role}"],
            {"StringEquals": {"iam:PassedToService": "rolesanywhere.amazonaws.com"}},
        ),
        # Only to refuse an account that holds staging.
        "RefuseAnAccountHoldingStaging": (["iam:GetRole"], [f"{iam}:role/{staging.role}"], None),
        "BrokerUserFallback": (
            [
                "iam:GetUser",
                "iam:CreateUser",
                "iam:TagUser",
                "iam:DeleteUser",
                "iam:PutUserPolicy",
                "iam:ListUserPolicies",
                "iam:DeleteUserPolicy",
                "iam:ListAccessKeys",
                "iam:CreateAccessKey",
                "iam:DeleteAccessKey",
            ],
            [f"{iam}:user/{prod.user}"],
            None,
        ),
        # CreateKey has no resource; only the kind of key bootstrap makes.
        "SecretsKeyCreate": (["kms:CreateKey"], ["*"], {"StringEquals": KEY_KIND}),
        # CreateKey's caller must hold PutKeyPolicy on the key it creates (the KMS policy
        # lockout safety check), before the new key's tags can apply: no tag condition here.
        "SecretsKeySetUp": (
            ["kms:DescribeKey", "kms:TagResource", "kms:CreateAlias", "kms:PutKeyPolicy"],
            [f"{kms}:key/*"],
            None,
        ),
        "SecretsKeyProductionOnly": (["kms:EnableKeyRotation"], [f"{kms}:key/*"], tagged),
        "SecretsKeyAlias": (
            ["kms:DescribeKey", "kms:CreateAlias"],
            [f"{kms}:{prod.kms_alias}"],
            None,
        ),
        "RolesAnywhereList": (  # no resource types for these
            [
                "rolesanywhere:ListTrustAnchors",
                "rolesanywhere:ListProfiles",
                "rolesanywhere:CreateTrustAnchor",
                "rolesanywhere:CreateProfile",
            ],
            ["*"],
            None,
        ),
        "RolesAnywhereTag": (["rolesanywhere:TagResource"], ra_resources, None),
        "RolesAnywhereProductionOnly": (
            [
                "rolesanywhere:UpdateTrustAnchor",
                "rolesanywhere:EnableTrustAnchor",
                "rolesanywhere:UpdateProfile",
                "rolesanywhere:EnableProfile",
            ],
            ra_resources,
            tagged,
        ),
    }


def as_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else [value]


def test_the_deployer_policy_is_exactly_production_s_resources() -> None:
    def resource(value: Any) -> str:
        return str(value["Sub"] if isinstance(value, dict) else value)

    found = {
        s["Sid"]: (
            sorted(as_list(s["Action"])),
            sorted(resource(r) for r in as_list(s["Resource"])),
            s.get("Condition"),
        )
        for s in statements()
    }
    expected = {
        sid: (sorted(actions), sorted(resources), condition)
        for sid, (actions, resources, condition) in expected_deployer_policy().items()
    }
    assert found == expected
    assert "cloudoptics-staging" not in json.dumps(statements())


#: The immutable subject prefix GitHub's OIDC reference uses as its example (not this
#: repository's: RB-25 step 3 reads that from the API).
SUBJECT_PREFIX = "repo:octo-org@123456/octo-repo@456789"


def test_only_production_setup_in_this_repository_s_production_environment_is_trusted() -> None:
    """The subject is GitHub's immutable form (owner and repository IDs, the default for
    repositories created after 15 July 2026), read at stack creation, never typed here; the
    workflow is Production setup on main (job_workflow_ref)."""
    template = deployer()
    params = template["Parameters"]
    assert params["GitHubRepository"]["Default"] == REPO
    prefix = params["GitHubSubjectPrefix"]
    assert "Default" not in prefix
    assert re.fullmatch(prefix["AllowedPattern"], SUBJECT_PREFIX)
    for other in (
        f"repo:{REPO}",  # the name-only form, which GitHub does not send for this repository
        "repo:octo-org@123456/octo-repo",
        "repo:octo-org@x/octo-repo@456789",
        "repo:octo-org@/octo-repo@",
        "repo:octo-org@123456/octo-repo@456789:environment:staging",
    ):
        assert not re.fullmatch(prefix["AllowedPattern"], other), other
    trust = template["Resources"]["DeployerRole"]["Properties"]["AssumeRolePolicyDocument"]
    (statement,) = trust["Statement"]
    assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert statement["Condition"] == {
        "StringEquals": {
            "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
            "token.actions.githubusercontent.com:sub": {
                "Sub": "${GitHubSubjectPrefix}:environment:production"
            },
            "token.actions.githubusercontent.com:job_workflow_ref": {
                "Sub": "${GitHubRepository}/.github/workflows/production-setup.yml@refs/heads/main"
            },
        }
    }
    # The one job that asks GitHub for a token in the production environment is that one.
    asking = {
        (w, n)
        for w, n, job in jobs_of_all_workflows()
        if (job.get("permissions") or {}).get("id-token") == "write"
        and "production" in environments_a_job_can_request(w, job)
    }
    assert asking == {("production-setup.yml", "setup")}


def test_the_deployer_template_passes_cfn_lint() -> None:
    from cfnlint.api import ManualArgs, lint_file

    matches = lint_file(DEPLOYER, config=ManualArgs(regions=["eu-west-2"]))
    assert not matches, "\n".join(str(m) for m in matches)


# --- GitHub: secrets, environments, branches, triggers --------------------------------------

PRODUCTION_WORKFLOWS = ("production-setup.yml", "deploy-production.yml")
#: The only jobs that may run in the `production` environment.
PRODUCTION_JOBS = {
    ("deploy-production.yml", "promote"),
    ("deploy-production.yml", "rollback"),
    ("production-setup.yml", "setup"),
    ("restore-test.yml", "restore-production"),
}
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
#: secrets.NAME, secrets['NAME'], secrets["NAME"]; anything else (toJSON(secrets),
#: secrets[inputs.x]) reads every secret at once.
CONTEXT_READ = re.compile(
    r"(?<![\w.])(secrets|vars)\b"
    r"(?:\.([A-Za-z_][A-Za-z0-9_]*)|\[\s*'([^']*)'\s*\]|\[\s*\"([^\"]*)\"\s*\])?"
)


def strings(node: Any) -> Any:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from strings(key)
            yield from strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from strings(value)


def references(node: Any) -> set[str]:
    """The secret and variable names a workflow fragment reads, in any syntax."""
    found = set()
    for text in strings(node):
        for expression in EXPRESSION.findall(text):
            for m in CONTEXT_READ.finditer(expression):
                found.add(m.group(2) or m.group(3) or m.group(4) or f"<every {m.group(1)}>")
    return found


def test_secret_references_are_found_in_every_syntax() -> None:
    job = {
        "env": {
            "A": "${{ secrets.PRODUCTION_A }}",
            "B": "${{ secrets['DIGITALOCEAN_TOKEN'] }}",
            "C": '${{ secrets[ "X" ] }}',
            "D": "${{ toJSON(secrets) }}",
            "E": "${{ vars.Y || inputs.secrets }}",
        }
    }
    assert references(job) == {"PRODUCTION_A", "DIGITALOCEAN_TOKEN", "X", "<every secrets>", "Y"}


def jobs_of_all_workflows() -> list[tuple[str, str, dict[str, Any]]]:
    found = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        for name, job in (yaml_file(path).get("jobs") or {}).items():
            found.append((path.name, name, job))
    return found


def environment(job: dict[str, Any]) -> str | None:
    env = job.get("environment")
    return env.get("name") if isinstance(env, dict) else env


def environments_a_job_can_request(workflow_name: str, job: dict[str, Any]) -> set[str]:
    """Every GitHub environment the job can run in (lower case: names ignore case)."""
    env = environment(job)
    if env is None:
        return set()
    from_input = re.fullmatch(r"\$\{\{\s*inputs\.([A-Za-z0-9_-]+)\s*\}\}", env.strip())
    if from_input:
        spec = triggers(workflow(workflow_name))["workflow_dispatch"]["inputs"][from_input[1]]
        assert spec.get("type") == "choice", f"{workflow_name}: a free-text environment input"
        return {str(o).lower() for o in spec["options"]}
    assert "${{" not in env, f"{workflow_name}: an environment chosen by an expression"
    return {env.lower()}


def test_only_the_production_jobs_can_run_in_the_production_environment() -> None:
    """A job that could name `production` would get its secrets and its OIDC subject once a
    reviewer approved it: only the four production jobs can."""
    can = {
        (w, n)
        for w, n, job in jobs_of_all_workflows()
        if "production" in environments_a_job_can_request(w, job)
    }
    assert can == PRODUCTION_JOBS
    staging = triggers(workflow("staging-setup.yml"))["workflow_dispatch"]["inputs"]
    assert staging["environment"]["options"] == ["github-pages", "staging"]
    assert staging["environment"]["default"] == "github-pages"  # unchanged


def test_oidc_tokens_are_asked_for_by_the_jobs_that_use_them_only() -> None:
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        top = yaml_file(path).get("permissions") or {}
        assert top.get("id-token") != "write", f"{path.name}: id-token for every job"
    asking = {
        (w, n)
        for w, n, job in jobs_of_all_workflows()
        if (job.get("permissions") or {}).get("id-token") == "write"
    }
    assert ("staging-setup.yml", "setup") in asking  # Azure sign-in (ADR-020)
    assert {(w, n) for w, n in asking if w in PRODUCTION_WORKFLOWS} == {
        ("production-setup.yml", "setup")
    }


def test_production_jobs_read_only_production_secrets_and_variables() -> None:
    """An environment secret only wins over a repository secret of the SAME name, so a
    production job reading DIGITALOCEAN_TOKEN would get staging's when production's is
    missing. Production's names all start PRODUCTION_ and live in the production environment."""
    production_jobs = [
        (w, n, j) for w, n, j in jobs_of_all_workflows() if environment(j) == "production"
    ]
    assert {(w, n) for w, n, _ in production_jobs} == PRODUCTION_JOBS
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
    # A production restore test never overlaps a production change.
    assert restore["concurrency"] == {"group": "production", "cancel-in-progress": False}


@pytest.mark.parametrize("name", (*PRODUCTION_WORKFLOWS, "restore-test.yml"))
def test_production_steps_take_values_through_env_never_inline(name: str) -> None:
    """Inputs and outputs reach a script through `env`, never pasted into it."""
    for job_name, job in workflow(name)["jobs"].items():
        for step in job["steps"]:
            assert "${{" not in step.get("run", ""), (name, job_name, step.get("name"))


def step_index(job: dict[str, Any], name: str) -> int:
    (index,) = [i for i, s in enumerate(job["steps"]) if s.get("name") == name]
    return index


def steps_running(job: dict[str, Any], needle: str) -> list[int]:
    return [i for i, s in enumerate(job["steps"]) if needle in str(s.get("run", ""))]


def conditional_steps(job: dict[str, Any]) -> dict[str, str]:
    """The steps of a job that may not run, by name, with their condition."""
    return {
        str(s.get("name", s.get("uses", s.get("run")))): s["if"] for s in job["steps"] if "if" in s
    }


def test_deploy_production_promotes_only_what_the_approver_saw_after_the_checks() -> None:
    wf = workflow("deploy-production.yml")
    assert wf["env"]["IDENTITY"] == SIGNER
    assert set(triggers(wf)["workflow_dispatch"]["inputs"]) == {"action", "commit", "deployment"}
    release, promote = wf["jobs"]["release"], wf["jobs"]["promote"]
    assert "environment" not in release and not references(release)  # no secret before approval
    (verify,) = [s for s in release["steps"] if "production-release.sh" in str(s.get("run", ""))]
    assert release["outputs"]["digest"] == f"${{{{ steps.{verify['id']}.outputs.digest }}}}"
    assert promote["needs"] == "release"
    assert promote["env"]["RELEASE_DIGEST"] == "${{ needs.release.outputs.digest }}"
    assert promote["env"]["RELEASE_COMMIT"] == "${{ needs.release.outputs.commit }}"
    again = step_index(promote, "Verify again after approval")
    compare = step_index(promote, "Compare with what production runs")
    branch = step_index(promote, "Point the release branch at the commit")
    (deploy,) = steps_running(promote, "provision.py app")
    assert again < compare < branch < deploy
    assert environment(promote) == "production"
    rollback = wf["jobs"]["rollback"]
    check = step_index(rollback, "Refuse when the releases differ in migrations")
    roll = step_index(rollback, "Roll back")
    assert check < roll
    # Every check runs: only the failure explanations are conditional.
    assert not conditional_steps(release)
    assert conditional_steps(promote) == {
        "Explain a failed deployment": "failure() && env.APP_ID != ''"
    }
    assert conditional_steps(rollback) == {
        "Explain a failed rollback": "failure() && env.PREVIOUS_DEPLOYMENT != ''"
    }


def test_production_setup_shows_the_release_first_and_checks_it_before_any_change() -> None:
    wf = workflow("production-setup.yml")
    release, setup = wf["jobs"]["release"], wf["jobs"]["setup"]
    assert "environment" not in release and not references(release)  # no secret before approval
    assert "permissions" not in release  # the workflow's contents: read
    assert release["outputs"] == {
        "commit": "${{ steps.release.outputs.commit }}",
        "digest": "${{ steps.release.outputs.digest }}",
    }
    assert setup["needs"] == "release" and environment(setup) == "production"
    assert setup["env"]["IDENTITY"] == SIGNER
    order = [
        step_index(setup, "Verify the release again"),
        step_index(setup, "Compare with what production runs"),
        step_index(setup, "Point the release branch at the commit"),
        step_index(setup, "Use the release's scripts, spec and templates"),
        step_index(setup, "Set up production's AWS account"),
        step_index(setup, "Check the broker credentials"),  # before the app gets them
        step_index(setup, "Apply settings to App Platform and deploy"),
    ]
    assert order == sorted(order)
    assert setup["steps"][order[1]]["id"] == "release"
    app = setup["steps"][order[-1]]
    assert app["env"]["RELEASE_COMMIT"] == "${{ steps.release.outputs.commit }}"
    assert app["env"]["RELEASE_DIGEST"] == "${{ steps.release.outputs.digest }}"
    assert setup["permissions"] == {"contents": "write", "id-token": "write"}
    # Every check runs; staging's release is verified again (release=current is checked against
    # production in the next step), and only the failure explanation is otherwise conditional.
    assert not conditional_steps(release)
    assert conditional_steps(setup) == {
        "Verify the release again": "inputs.release == 'staging'",
        "Explain a failed deployment": "failure() && env.APP_ID != ''",
    }


def test_staging_workflows_are_unchanged_in_what_they_read() -> None:
    """Staging's workflows keep their existing secret names and environment."""
    staging = workflow("deploy-staging.yml")
    assert environment(staging["jobs"]["deploy"]) == "staging"
    assert "DIGITALOCEAN_TOKEN" in references(staging)
    assert environment(workflow("restore-test.yml")["jobs"]["restore"]) == "staging"


# --- the steps and their scripts, run against fake tools and a real git history --------------

COMPARE_SCRIPT = ROOT / "scripts" / "production-compare.sh"
OTHER_DIGEST = "sha256:" + "e" * 64
FAKES = {
    "curl": "#!/usr/bin/env bash\nprintf '%s' \"$FAKE_HEALTHZ\"\n",
    # provision.py as the steps call it; logs whether a DigitalOcean token was present.
    "uv": (
        "#!/usr/bin/env bash\n"
        'echo "$* token=${DIGITALOCEAN_TOKEN:-none}" >> "$FAKE_UV_LOG"\n'
        'case "$*" in\n'
        '  "run python infra/digitalocean/provision.py public-url") echo "$FAKE_STAGING_URL" ;;\n'
        '  "run python infra/digitalocean/provision.py release")\n'
        '    printf \'commit=%s\\ndigest=%s\\n\' "$FAKE_LIVE_COMMIT" "$FAKE_LIVE_DIGEST" ;;\n'
        '  *) echo "fake uv: unexpected $*" >&2; exit 2 ;;\n'
        "esac\n"
    ),
    # cosign verify against a registry (FAKE_TAG_DIGEST: what every sha-<commit> tag points
    # to; FAKE_SIGNED: "<digest>=<commit>" for each signed image and the commit its
    # certificate names) and certificates saying FAKE_CERT_*. As with cosign, a flag left out
    # is a claim nobody checks.
    "cosign": (
        "#!/usr/bin/env bash\n"
        'echo "$*" >> "$FAKE_COSIGN_LOG"\n'
        '[ "$1" = verify ] || exit 2\n'
        "ref=$2\n"
        "shift 2\n"
        'case "$ref" in\n'
        "  *@sha256:*) digest=${ref##*@} ;;\n"
        "  *:sha-*) digest=$FAKE_TAG_DIGEST ;;\n"
        '  *) echo "fake cosign: unexpected reference $ref" >&2; exit 2 ;;\n'
        "esac\n"
        'sha=""\n'
        "for pair in $FAKE_SIGNED; do\n"
        '  if [ "${pair%%=*}" = "$digest" ]; then sha=${pair#*=}; fi\n'
        "done\n"
        '[ -n "$sha" ] || { echo "Error: no signatures found" >&2; exit 1; }\n'
        "while [ $# -gt 0 ]; do\n"
        '  [ $# -ge 2 ] || { echo "fake cosign: $1 has no value" >&2; exit 2; }\n'
        '  case "$1" in\n'
        "    --certificate-identity) want=$FAKE_CERT_IDENTITY ;;\n"
        "    --certificate-oidc-issuer) want=$FAKE_CERT_ISSUER ;;\n"
        "    --certificate-github-workflow-repository) want=$FAKE_CERT_REPOSITORY ;;\n"
        "    --certificate-github-workflow-sha) want=$sha ;;\n"
        "    --certificate-github-workflow-trigger) want=$FAKE_CERT_TRIGGER ;;\n"
        '    *) echo "fake cosign: flag $1 not expected" >&2; exit 2 ;;\n'
        "  esac\n"
        '  [ "$2" = "$want" ] || {\n'
        '    echo "Error: none of the expected identities matched" >&2; exit 1; }\n'
        "  shift 2\n"
        "done\n"
        'printf \'[{"critical":{"image":{"docker-manifest-digest":"%s"}}}]\\n\' '
        '"${FAKE_ANSWER_DIGEST:-$digest}"\n'
    ),
}
#: GitHub's context in the harness: the repository is owner/repo.
GITHUB = {"github.repository": "owner/repo", "github.repository_owner": "owner"}
FAKE_IDENTITY = "https://github.com/owner/repo/.github/workflows/container.yml@refs/heads/main"
NAMED = re.compile(r"\b(c[0-4]|side)\b")


class History:
    """A git repository shaped like ours, with the scripts in place and origin/main set:
    main is c0 - c1 (adds a migration) - c2 - c3 (changes a published template) - c4 (deletes
    a migration); ``side`` is a commit off c2 that never reached main."""

    def __init__(self, root: Path, bash: str) -> None:
        self.root, self.bash = root, bash
        self.bin = root.parent / "bin"
        self.commits: dict[str, str] = {}

    def git(self, *args: str) -> str:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        done = subprocess.run(  # noqa: S603 - git on a temporary repository
            ["git", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],  # noqa: S607
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    def commit(self, name: str, files: dict[str, str | None]) -> None:
        for rel, text in files.items():
            path = self.root / rel
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8", newline="\n")
        self.git("add", "-A", ".")
        self.git("commit", "-q", "-m", name)
        self.commits[name] = self.git("rev-parse", "HEAD")

    def build(self) -> None:
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        migrations, templates = "apps/api/migrations/versions", "infra/cloudformation/published"
        self.commit(
            "c0",
            {
                f"{migrations}/0001_first.py": "first\n",
                f"{templates}/cloudoptics-access.yaml": "v1\n",
                "README.md": "0\n",
            },
        )
        self.commit("c1", {f"{migrations}/0002_second.py": "second\n"})
        self.commit("c2", {"README.md": "2\n"})
        self.git("checkout", "-q", "--detach", self.commits["c2"])
        self.commit("side", {"README.md": "side\n"})
        self.git("checkout", "-q", "main")
        self.commit("c3", {f"{templates}/cloudoptics-access.yaml": "v2\n"})
        self.commit("c4", {f"{migrations}/0001_first.py": None})
        self.git("update-ref", "refs/remotes/origin/main", self.commits["c4"])
        # origin: a bare repository the release-branch steps push to (origin/main stays the
        # ref set above: nothing here fetches).
        self.origin = self.root.parent / "origin.git"
        self.git("init", "-q", "--bare", str(self.origin))
        self.git("remote", "add", "origin", str(self.origin))
        for script in (RELEASE_SCRIPT, COMPARE_SCRIPT):
            target = self.root / "scripts" / script.name
            target.parent.mkdir(exist_ok=True)
            target.write_text(script.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
            target.chmod(target.stat().st_mode | stat.S_IEXEC)
        self.bin.mkdir()
        for name, body in FAKES.items():
            path = self.bin / name
            path.write_text(body, encoding="utf-8", newline="\n")
            path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def __getitem__(self, name: str) -> str:
        return self.commits[name]

    def origin_branch(self, branch: str) -> str:
        """What a branch of origin points at ("" when it does not exist)."""
        ref = f"refs/heads/{branch}"
        return self.git(
            "--git-dir", str(self.origin), "for-each-ref", "--format=%(objectname)", ref
        )

    def set_origin_branch(self, branch: str, commit: str | None) -> None:
        """Point a branch of origin at a commit, or delete it (None)."""
        ref = f"refs/heads/{branch}"
        if commit is None:
            self.git("--git-dir", str(self.origin), "update-ref", "-d", ref)
        else:
            self.git("--git-dir", str(self.origin), "update-ref", ref, self.named(commit))

    def named(self, text: str) -> str:
        """``text`` with the commit names (c0..c4, side) replaced by their SHAs."""
        return NAMED.sub(lambda m: self.commits[m[0]], text)

    def env(self, **overrides: str) -> dict[str, str]:
        """A clean environment (no stray token from the machine running the tests)."""
        keep = ("HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "PATHEXT")
        (self.root.parent / "github_output").write_text("", encoding="utf-8")
        for log in ("cosign.log", "uv.log"):
            (self.root.parent / log).write_text("", encoding="utf-8")
        return {
            **{k: os.environ[k] for k in keep if k in os.environ},
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(self.root.parent / "github_output"),
            "RUNNER_TEMP": str(self.root.parent),
            "FAKE_COSIGN_LOG": str(self.root.parent / "cosign.log"),
            "FAKE_UV_LOG": str(self.root.parent / "uv.log"),
            "FAKE_STAGING_URL": "https://staging.example",
            "FAKE_HEALTHZ": json.dumps({"status": "ok", "build": self["c2"]}),
            "FAKE_LIVE_COMMIT": "",
            "FAKE_LIVE_DIGEST": "",
            "FAKE_TAG_DIGEST": DIGEST,
            "FAKE_SIGNED": f"{DIGEST}={self['c2']}",
            "FAKE_CERT_IDENTITY": FAKE_IDENTITY,
            "FAKE_CERT_ISSUER": ISSUER,
            "FAKE_CERT_REPOSITORY": "owner/repo",
            "FAKE_CERT_TRIGGER": "push",
            **{k: self.named(v) for k, v in overrides.items()},
        }

    def outputs(self) -> dict[str, str]:
        text = (self.root.parent / "github_output").read_text(encoding="utf-8")
        return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)

    def log(self, name: str) -> str:
        return (self.root.parent / f"{name}.log").read_text(encoding="utf-8")

    def run(self, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - our scripts, fake tools
            [self.bash, *args], cwd=self.root, env=env, capture_output=True, text=True, check=False
        )

    def script(self, name: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run([f"scripts/{name}", *map(self.named, args)], self.env(**env))

    def step(
        self, workflow_name: str, job: str, step: str, context: dict[str, str], **env: str
    ) -> subprocess.CompletedProcess[str]:
        """One workflow step's `run`, with the workflow's, the job's and the step's `env`
        evaluated from ``context`` (unknown secrets and variables are empty, as on GitHub)."""
        wf = workflow(workflow_name)
        job_def = wf["jobs"][job]
        (step_def,) = [s for s in job_def["steps"] if s.get("name") == step]
        context = {**GITHUB, **{k: self.named(v) for k, v in context.items()}}
        values: dict[str, str] = {}
        for layer in (wf.get("env") or {}, job_def.get("env") or {}, step_def.get("env") or {}):
            values |= {k: evaluate(str(v), context) for k, v in layer.items()}
        script = ["--noprofile", "--norc", "-eo", "pipefail", "-c", step_def["run"]]
        return self.run(script, self.env(**values, **env))


def evaluate(text: str, context: dict[str, str]) -> str:
    def one(match: re.Match[str]) -> str:
        for part in match[1].split("||"):
            name = part.strip()
            if name in context:
                value = context[name]
            elif name.startswith(("secrets.", "vars.")):
                value = ""
            else:
                raise KeyError(f"the test gives no value for {name}")
            if value:
                return value
        return ""

    return EXPRESSION.sub(one, text)


@pytest.fixture(scope="module")
def history(tmp_path_factory: pytest.TempPathFactory) -> History:
    bash, jq, git = shutil.which("bash"), shutil.which("jq"), shutil.which("git")
    if not (bash and jq and git):
        pytest.skip("needs bash, jq and git (CI has all three)")
    repo = History(tmp_path_factory.mktemp("history") / "repo", bash)
    repo.build()
    return repo


def script_env(**env: str) -> dict[str, str]:
    return {
        "IMAGE": "ghcr.io/owner/cloudoptics-api",
        "IDENTITY": FAKE_IDENTITY,
        "REPOSITORY": "owner/repo",
        "STAGING_URL": "https://staging.example",
        **env,
    }


def test_the_release_is_what_staging_runs_signed_for_exactly_that_commit(
    history: History,
) -> None:
    result = history.script("production-release.sh", **script_env())
    assert result.returncode == 0, result.stdout + result.stderr
    assert history.outputs() == {"commit": history["c2"], "digest": DIGEST}
    (call,) = history.log("cosign").splitlines()
    assert call.split() == [
        "verify",
        f"ghcr.io/owner/cloudoptics-api:sha-{history['c2']}",
        *("--certificate-identity", FAKE_IDENTITY),
        *("--certificate-oidc-issuer", ISSUER),
        *("--certificate-github-workflow-repository", "owner/repo"),
        *("--certificate-github-workflow-sha", history["c2"]),
        *("--certificate-github-workflow-trigger", "push"),
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"FAKE_HEALTHZ": '{"status": "ok", "build": null}'}, "reports no build commit"),
        ({"EXPECTED_COMMIT": "c1"}, "not the requested"),
        ({"FAKE_HEALTHZ": '{"build": "side"}', "FAKE_SIGNED": f"{DIGEST}=side"}, "not on main"),
        ({"FAKE_SIGNED": ""}, "no signatures found"),
        # The certificate must name container.yml on main, GitHub's issuer, this repository,
        # a push, and this very commit: each claim is checked.
        ({"FAKE_CERT_IDENTITY": FAKE_IDENTITY.replace("container", "other")}, "identities"),
        ({"FAKE_CERT_ISSUER": "https://accounts.example.com"}, "identities"),
        ({"FAKE_CERT_REPOSITORY": "fork/repo"}, "identities"),
        ({"FAKE_CERT_TRIGGER": "workflow_dispatch"}, "identities"),
        ({"FAKE_SIGNED": f"{DIGEST}=c1"}, "identities"),  # sha-<c2> moved to c1's build
        ({"FAKE_ANSWER_DIGEST": "main"}, "no verified digest"),
        # After approval the approved digest itself must verify, whatever the tag says.
        ({"EXPECTED_DIGEST": OTHER_DIGEST}, "no signatures found"),
        ({"EXPECTED_DIGEST": DIGEST, "FAKE_ANSWER_DIGEST": OTHER_DIGEST}, "registry answered"),
        ({"EXPECTED_DIGEST": "latest"}, "not an image digest"),
        ({"STAGING_URL": "", "RELEASE_COMMIT": ""}, "no release commit"),
        ({"STAGING_URL": "", "RELEASE_COMMIT": "side"}, "is not on main"),
    ],
)
def test_the_release_script_refuses(history: History, change: dict[str, str], message: str) -> None:
    result = history.script("production-release.sh", **script_env(**change))
    assert result.returncode != 0
    assert message in result.stdout + result.stderr
    assert history.outputs() == {}


def test_after_approval_the_approved_digest_is_verified_not_the_tag(history: History) -> None:
    """The tag sha-<commit> may move (the build re-run); the approved digest stays."""
    result = history.script(
        "production-release.sh",
        **script_env(
            EXPECTED_DIGEST=DIGEST,
            FAKE_TAG_DIGEST=OTHER_DIGEST,
            FAKE_SIGNED=f"{DIGEST}=c2 {OTHER_DIGEST}=c2",
        ),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert history.outputs() == {"commit": history["c2"], "digest": DIGEST}
    assert f"cloudoptics-api@{DIGEST} " in history.log("cosign")


@pytest.mark.parametrize(
    ("mode", "live", "release", "message"),
    [
        ("promote", "c1", "c2", ""),
        ("promote", "c2", "c2", ""),
        ("promote", "c2", "c1", "is not newer"),
        ("setup", "c2", "c1", "is not newer"),
        ("promote", "c2", "c3", "customer templates"),
        ("setup", "c2", "c3", ""),  # Production setup uploads the templates first
        ("promote", "c3", "c4", "lacks database migrations"),
        ("setup", "c3", "c4", "lacks database migrations"),
        ("promote", "c1", "side", "is not on main"),
        ("promote", "c1", "abc", "not a 40-character commit"),
        ("rollback", "c1", "c0", "differ in database migrations"),
        ("rollback", "c4", "c3", "differ in database migrations"),
        ("rollback", "c2", "c1", ""),
        ("rollback", "c3", "c2", ""),  # the templates differ: a warning only
        ("rollback", "side", "c2", "is not on main"),
    ],
)
def test_the_comparison_with_production(
    history: History, mode: str, live: str, release: str, message: str
) -> None:
    result = history.script("production-compare.sh", mode, live, release)
    if message:
        assert result.returncode == 1, result.stdout + result.stderr
        assert message in result.stdout
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "refusing" not in result.stdout


def test_the_comparison_needs_a_known_mode(history: History) -> None:
    assert history.script("production-compare.sh", "deploy", "c1", "c2").returncode == 2


# Deploy production, step by step.


def approved(commit: str = "c2", digest: str = DIGEST) -> dict[str, str]:
    """What the release job handed on, and production's token, as the approved job sees them."""
    return {
        "needs.release.outputs.commit": commit,
        "needs.release.outputs.digest": digest,
        "secrets.PRODUCTION_DIGITALOCEAN_TOKEN": "production-token",
    }


def test_promote_verifies_the_approved_digest_again_without_a_production_token(
    history: History,
) -> None:
    step = ("deploy-production.yml", "promote", "Verify again after approval")
    ok = history.step(*step, approved())
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "public-url token=none" in history.log("uv")  # staging's address, no token
    # The tag moved to another signed build while the run waited: the approved digest is
    # what must verify, and here it no longer does.
    moved = history.step(
        *step, approved(), FAKE_TAG_DIGEST=OTHER_DIGEST, FAKE_SIGNED=f"{OTHER_DIGEST}=c2"
    )
    assert moved.returncode != 0
    # Staging moved on to another commit.
    staging_moved = history.step(*step, approved(), FAKE_HEALTHZ='{"build": "c3"}')
    assert staging_moved.returncode != 0
    assert "not the requested" in staging_moved.stdout


@pytest.mark.parametrize(
    ("live", "release", "message"),
    [
        ("c1", "c2", ""),
        ("c2", "c1", "is not newer"),
        ("c2", "c3", "customer templates"),
        ("", "c2", "no app yet"),
    ],
)
def test_promote_compares_with_what_production_runs(
    history: History, live: str, release: str, message: str
) -> None:
    result = history.step(
        "deploy-production.yml",
        "promote",
        "Compare with what production runs",
        approved(release),
        FAKE_LIVE_COMMIT=live,
        FAKE_LIVE_DIGEST=OLD_DIGEST if live else "",
    )
    assert (result.returncode == 0) == (not message), result.stdout + result.stderr
    assert message in result.stdout
    assert "release token=production-token" in history.log("uv")


@pytest.mark.parametrize(
    ("current", "target", "refused"),
    [("c1", "c0", True), ("c2", "c1", False), ("c4", "c3", True)],
)
def test_rollback_is_refused_when_the_releases_differ_in_migrations(
    history: History, current: str, target: str, refused: bool
) -> None:
    result = history.step(
        "deploy-production.yml",
        "rollback",
        "Refuse when the releases differ in migrations",
        {},
        CURRENT_COMMIT=current,
        TARGET_COMMIT=target,
    )
    assert (result.returncode != 0) == refused, result.stdout + result.stderr


# Production setup, step by step.


@pytest.mark.parametrize(
    ("workflow_name", "job", "context"),
    [
        ("deploy-production.yml", "promote", approved()),
        ("production-setup.yml", "setup", {"steps.release.outputs.commit": "c2"}),
    ],
)
def test_the_release_branch_is_made_once_and_never_moved(
    history: History, workflow_name: str, job: str, context: dict[str, str]
) -> None:
    """App Platform builds the static sites from production/<commit>: the step creates it at
    the commit, accepts it when it already points there, and refuses when it points elsewhere
    (it never moves it)."""
    step = (workflow_name, job, "Point the release branch at the commit")
    branch = f"production/{history['c2']}"
    history.set_origin_branch(branch, None)
    made = history.step(*step, context)
    assert made.returncode == 0, made.stdout + made.stderr
    assert history.origin_branch(branch) == history["c2"]
    again = history.step(*step, context)
    assert again.returncode == 0, again.stdout + again.stderr
    assert history.origin_branch(branch) == history["c2"]
    history.set_origin_branch(branch, "c1")
    elsewhere = history.step(*step, context)
    assert elsewhere.returncode != 0
    assert "points elsewhere" in elsewhere.stdout
    assert history.origin_branch(branch) == history["c1"]  # refused, not moved
    history.set_origin_branch(branch, None)


def setup_inputs(release: str, commit: str = "") -> dict[str, str]:
    return {"inputs.release": release, "inputs.commit": commit}


def test_setup_shows_staging_s_release_before_approval(history: History) -> None:
    result = history.step(
        "production-setup.yml", "release", "The release, verified", setup_inputs("staging")
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert history.outputs() == {"commit": history["c2"], "digest": DIGEST}
    assert "token=none" in history.log("uv")


@pytest.mark.parametrize(
    ("commit", "message"),
    [
        ("c2", ""),
        ("", "needs commit"),
        ("side", "is not on main"),  # never checked out or run
        ("abc", "no release commit"),
    ],
)
def test_setup_shows_production_s_current_release_only_from_main(
    history: History, commit: str, message: str
) -> None:
    result = history.step(
        "production-setup.yml",
        "release",
        "The release, verified",
        setup_inputs("current", commit),
        FAKE_SIGNED=f"{DIGEST}={commit}",
    )
    assert (result.returncode == 0) == (not message), result.stdout + result.stderr
    assert message in result.stdout
    if not message:
        assert history.outputs() == {"commit": history["c2"], "digest": DIGEST}


def test_setup_verifies_staging_s_release_again_after_approval(history: History) -> None:
    step = ("production-setup.yml", "setup", "Verify the release again")
    context = {**setup_inputs("staging"), **approved()}
    ok = history.step(*step, context)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "public-url token=none" in history.log("uv")
    staging_moved = history.step(*step, context, FAKE_HEALTHZ='{"build": "c3"}')
    assert staging_moved.returncode != 0
    assert "not the requested" in staging_moved.stdout
    # The tag moved to another signed build while the run waited: the approved digest is
    # what must verify, and here it no longer does.
    moved = history.step(
        *step, context, FAKE_TAG_DIGEST=OTHER_DIGEST, FAKE_SIGNED=f"{OTHER_DIGEST}=c2"
    )
    assert moved.returncode != 0


@pytest.mark.parametrize(
    ("release", "approved_commit", "live", "live_digest", "signed", "message", "runs"),
    [
        # release=staging: production's release must not be newer than the approved one.
        ("staging", "c2", "", "", "", "", ("c2", DIGEST)),
        ("staging", "c2", "c1", OLD_DIGEST, "", "", ("c2", DIGEST)),
        ("staging", "c1", "c2", DIGEST, "", "is not newer", None),
        ("staging", "c4", "c3", DIGEST, "", "lacks database migrations", None),
        # release=current: production must still run the approved commit; its own image is
        # kept, and must be a signed build of that commit, on main.
        ("current", "c2", "c2", OTHER_DIGEST, f"{OTHER_DIGEST}=c2", "", ("c2", OTHER_DIGEST)),
        ("current", "c2", "c3", DIGEST, f"{DIGEST}=c3", "not the approved", None),
        ("current", "c2", "", "", "", "no app yet", None),
        ("current", "c2", "c2", OTHER_DIGEST, f"{OTHER_DIGEST}=c1", "identities", None),
        ("current", "side", "side", DIGEST, f"{DIGEST}=side", "is not on main", None),
    ],
)
def test_setup_compares_with_what_production_runs(
    history: History,
    release: str,
    approved_commit: str,
    live: str,
    live_digest: str,
    signed: str,
    message: str,
    runs: tuple[str, str] | None,
) -> None:
    result = history.step(
        "production-setup.yml",
        "setup",
        "Compare with what production runs",
        {**setup_inputs(release), **approved(approved_commit)},
        FAKE_LIVE_COMMIT=live,
        FAKE_LIVE_DIGEST=live_digest,
        FAKE_SIGNED=signed,
    )
    assert (result.returncode == 0) == (not message), result.stdout + result.stderr
    assert message in result.stdout + result.stderr
    if runs:
        assert history.outputs() == {"commit": history[runs[0]], "digest": runs[1]}
    else:
        assert history.outputs() == {}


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
