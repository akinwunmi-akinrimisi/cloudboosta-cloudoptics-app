"""The E2E job runs in Playwright's official image, at the version the lockfile installs (CI-FU).

Twice on 30 Dec 2026 ``playwright install --with-deps`` took 19 and 23 minutes on a slow mirror,
and the job was cancelled at its 25-minute limit with its tests passing. The job now runs in
mcr.microsoft.com/playwright, which holds the browsers and their system packages
(playwright.dev/docs/docker), so nothing is downloaded or installed with apt at run time.

What these tests hold e2e.yml to: the image's tag is the one version of @playwright/test,
playwright and playwright-core in pnpm-lock.yaml (an image of another version has other browser
builds, which that version cannot find), pinned by digest; no step installs a browser or runs apt;
the container runs as the runner's user with the flags Playwright's docs give, and reads the
runner's timezone database; PostgreSQL is reached by its service label; both suites still run;
the job keeps its 25-minute limit.
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
E2E = ROOT / ".github" / "workflows" / "e2e.yml"
LOCK = ROOT / "pnpm-lock.yaml"
PACKAGES = ("@playwright/test", "playwright", "playwright-core")
IMAGE = re.compile(
    r"mcr\.microsoft\.com/playwright:v(?P<version>\d+\.\d+\.\d+)-noble@sha256:[0-9a-f]{64}"
)
# A step that fetches a browser or a system package at run time.
INSTALLS = re.compile(
    r"playwright(-core)?\s+install|--with-deps|\bapt(-get)?\s|\bdpkg\s|install-deps"
)
# pnpm-lock.yaml is large: libyaml's safe loader where PyYAML has it, its Python one otherwise.
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
SUITES = ("pnpm --filter @cloudoptics/e2e test", "pnpm --filter @cloudoptics/e2e test:demo")
# The container's options, and nothing else (no --privileged, --cap-add, extra mounts...).
OPTIONS = ["--user", "1001", "--init", "--ipc=host"]
# The digest of an image tag, as MCR's registry gives it (the multi-arch index's).
DIGEST_COMMAND = (
    "curl -sI -H 'Accept: application/vnd.oci.image.index.v1+json' "
    "https://mcr.microsoft.com/v2/playwright/manifests/v{version}-noble "
    "| grep -i docker-content-digest"
)
ZONEINFO = "/usr/share/zoneinfo"


def flow() -> dict[str, Any]:
    return yaml.safe_load(E2E.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def runs(job: dict[str, Any]) -> list[str]:
    return [s.get("run", "") for s in job["steps"]]


def playwright_jobs(jobs: dict[str, Any]) -> dict[str, Any]:
    """Every job that runs a Playwright suite."""
    return {
        job_id: job
        for job_id, job in jobs.items()
        if any("@cloudoptics/e2e test" in r or "playwright test" in r for r in runs(job))
    }


def locked_versions(lock_text: str) -> set[str]:
    """Every version of Playwright's packages pnpm-lock.yaml installs: the e2e package's own
    entry, and each package and snapshot key (``playwright@1.66.0``, ``x@1(playwright@1.66.0)``)."""
    lock = yaml.load(lock_text, Loader=LOADER)  # noqa: S506 - a safe loader, in C when built
    found = {lock["importers"]["apps/e2e"]["devDependencies"]["@playwright/test"]["version"]}
    keys = [*lock.get("packages", {}), *lock.get("snapshots", {})]
    names = "|".join(re.escape(p) for p in PACKAGES)
    for key in keys:
        found |= {m["v"] for m in re.finditer(rf"(?:^|\()(?:{names})@(?P<v>[^()@\s]+)", key)}
    return found


def image_version(job: dict[str, Any]) -> str:
    container = job.get("container")
    image = container["image"] if isinstance(container, dict) else container
    assert isinstance(image, str), "the job runs in Playwright's image"
    match = IMAGE.fullmatch(image)
    assert match, f"{image}: mcr.microsoft.com/playwright:vX.Y.Z-noble@sha256:<digest>"
    return match["version"]


def mismatch(image: str, locked: str) -> str | None:
    """What to do when the E2E image's version is not the lockfile's Playwright version."""
    if image == locked:
        return None
    return (
        f"Playwright is {locked} in pnpm-lock.yaml but the E2E image is v{image}-noble: set the "
        f"tag to v{locked}-noble and its digest in .github/workflows/e2e.yml (digest: "
        + DIGEST_COMMAND.format(version=locked)
        + ")"
    )


def test_the_lockfile_installs_one_playwright_version() -> None:
    versions = locked_versions(LOCK.read_text(encoding="utf-8"))
    assert len(versions) == 1, (
        f"pnpm-lock.yaml installs Playwright {sorted(versions)}: the E2E image holds the browsers "
        "of one version, so @playwright/test, playwright and playwright-core must agree"
    )
    assert all(re.fullmatch(r"\d+\.\d+\.\d+", v) for v in versions), versions


def test_every_playwright_job_runs_in_the_image_of_the_locked_version() -> None:
    [version] = locked_versions(LOCK.read_text(encoding="utf-8"))
    jobs = playwright_jobs(flow()["jobs"])
    assert sorted(jobs) == ["e2e"]
    for job_id, job in jobs.items():
        problem = mismatch(image_version(job), version)
        assert problem is None, f"{job_id}: {problem}"


def test_a_mismatch_says_how_to_move_the_image() -> None:
    """A Playwright bump (Dependabot's, say) fails here first: the message names both versions
    and the edit to make, with the command that prints the new tag's digest."""
    assert mismatch("1.66.0", "1.66.0") is None
    problem = mismatch("1.66.0", "1.67.0")
    assert problem == (
        "Playwright is 1.67.0 in pnpm-lock.yaml but the E2E image is v1.66.0-noble: set the tag "
        "to v1.67.0-noble and its digest in .github/workflows/e2e.yml (digest: curl -sI -H "
        "'Accept: application/vnd.oci.image.index.v1+json' "
        "https://mcr.microsoft.com/v2/playwright/manifests/v1.67.0-noble "
        "| grep -i docker-content-digest)"
    )


def test_a_version_apart_from_the_lockfiles_is_caught() -> None:
    """The check itself: a lockfile moved to another version, or one holding two, fails."""
    lock = LOCK.read_text(encoding="utf-8")
    [version] = locked_versions(lock)
    assert locked_versions(lock.replace(f"playwright@{version}", "playwright@9.9.9")) == {
        version,
        "9.9.9",
    }
    moved = lock.replace(f"@{version}", "@9.9.9").replace(f"version: {version}", "version: 9.9.9")
    assert locked_versions(moved) == {"9.9.9"}
    job = {"container": {"image": "mcr.microsoft.com/playwright:v1.0.0-noble@sha256:" + "0" * 64}}
    assert image_version(job) == "1.0.0"
    for unpinned in ("mcr.microsoft.com/playwright:v1.0.0-noble", "mcr.microsoft.com/playwright"):
        with pytest.raises(AssertionError):
            image_version({"container": {"image": unpinned}})


def test_no_step_downloads_a_browser_or_runs_apt() -> None:
    """Browsers and their system packages come only from the image: no step installs them, and
    nothing points Playwright away from the image's browsers (PLAYWRIGHT_BROWSERS_PATH)."""
    workflow = flow()
    assert "PLAYWRIGHT_BROWSERS_PATH" not in workflow.get("env", {})
    for job_id, job in workflow["jobs"].items():
        assert "PLAYWRIGHT_BROWSERS_PATH" not in job.get("env", {}), job_id
        for s in job["steps"]:
            where = (job_id, s.get("name") or s.get("uses") or s.get("run"))
            assert not INSTALLS.search(s.get("run", "")), where
            assert "PLAYWRIGHT_BROWSERS_PATH" not in s.get("env", {}), where
            assert "playwright" not in s.get("uses", "").lower(), where
    for line in (
        "pnpm --filter @cloudoptics/e2e exec playwright install --with-deps webkit chromium",
        "npx playwright install chromium",
        "npx playwright install-deps",
        "sudo apt-get update",
        "apt install -y fonts-noto",
    ):
        assert INSTALLS.search(line), line


def test_the_container_runs_as_the_runners_user_with_playwrights_flags() -> None:
    for job_id, job in playwright_jobs(flow()["jobs"]).items():
        options = shlex.split(job["container"]["options"])
        # Not root: the checkout's owner, as in Playwright's GitHub Actions example.
        assert options[options.index("--user") + 1] == "1001", job_id
        # These options and no others: nothing widens what the job's code can reach.
        assert sorted(options) == sorted(OPTIONS), (job_id, options)
        # A container's steps would run in sh otherwise; bash runs them with pipefail.
        assert job["defaults"] == {"run": {"shell": "bash"}}, job_id
        assert not any("shell" in s for s in job["steps"]), job_id


def test_the_container_reads_the_runners_timezone_database() -> None:
    """The image has no /usr/share/zoneinfo, and Arrow on Linux reads the OS's timezone database
    for the bills' UTC timestamps: without it the test API's bill loader fails every month with
    ArrowInvalid (first run of this job in the image, 30 Dec 2026). The runner lends its own,
    read-only, in place of an apt install."""
    for job_id, job in playwright_jobs(flow()["jobs"]).items():
        assert job["container"]["volumes"] == ["/usr/share/zoneinfo:/usr/share/zoneinfo:ro"], job_id


def test_a_runner_without_a_timezone_database_fails_the_job_at_once(tmp_path: Path) -> None:
    """Docker creates an empty folder for a missing host path, and the bill loader would then fail
    every journey after minutes (ArrowInvalid). The job's first step fails in a line instead. Its
    script runs here against a folder without, then with, Etc/UTC."""
    for job_id, job in playwright_jobs(flow()["jobs"]).items():
        [mount] = job["container"]["volumes"]
        assert mount.split(":")[1] == ZONEINFO, job_id
        first = job["steps"][0]
        assert f"{ZONEINFO}/Etc/UTC" in first.get("run", ""), job_id
        bash = shutil.which("bash")
        assert bash, "bash runs the workflow's steps"
        folder = tmp_path / job_id
        folder.mkdir()
        script = first["run"].replace(ZONEINFO, folder.as_posix())
        for present in (False, True):
            if present:
                (folder / "Etc").mkdir()
                (folder / "Etc" / "UTC").write_bytes(b"TZif2")
            done = subprocess.run(  # noqa: S603 - the workflow's own step
                [bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert done.returncode == (0 if present else 1), (present, done.stdout, done.stderr)
            assert ("::error::" in done.stdout) is not present


def test_postgresql_is_reached_by_its_service_label_from_the_container() -> None:
    """From a container job the service's label is its host name and no port is mapped; from the
    runner (the k6 job) it is localhost with the port mapped (docs.github.com, service
    containers)."""
    for job_id, job in flow()["jobs"].items():
        [label] = job["services"]
        url = job["env"]["CLOUDOPTICS_E2E_ADMIN_URL"]
        host = url.split("@", 1)[1].split("/", 1)[0]
        if "container" in job:
            assert host == f"{label}:5432", job_id
            assert "ports" not in job["services"][label], job_id
        else:
            assert host == "localhost:5432", job_id
            assert job["services"][label]["ports"] == ["5432:5432"], job_id


def test_both_suites_still_run_and_the_job_keeps_its_limit() -> None:
    job = flow()["jobs"]["e2e"]
    assert job["timeout-minutes"] <= 25
    steps = {s.get("run"): s for s in job["steps"]}
    for suite in SUITES:
        assert suite in steps, suite
    # The demo suite runs even when the app's suite failed.
    assert steps[SUITES[1]]["if"] == "always()"
    assert steps[SUITES[0]]["env"]["E2E_A11Y_STRICT"] == "1"
    assert steps[SUITES[1]]["env"]["E2E_A11Y_STRICT"] == "1"


def test_no_suite_can_be_switched_off_or_have_its_failure_ignored() -> None:
    """GitHub's workflow syntax: a step's ``continue-on-error`` "Prevents a job from failing when
    a step fails", a job's lets the run pass when the job fails, and an ``if`` can skip a step or
    the whole job (a skipped job counts as passed for a required check). None of these may turn
    the axe or LCP gate into a green tick, as test_ci_backend_shards.py holds the backend jobs."""
    for job_id, job in playwright_jobs(flow()["jobs"]).items():
        assert "continue-on-error" not in job, job_id
        assert "if" not in job, job_id
        for s in job["steps"]:
            assert "continue-on-error" not in s, (job_id, s.get("name") or s.get("run"))
        steps = {s.get("run"): s for s in job["steps"]}
        # The app suite always runs; the demo suite runs even when the app suite failed.
        assert "if" not in steps[SUITES[0]], job_id
        assert steps[SUITES[1]]["if"] == "always()", job_id


def in_group(rules: dict[str, Any], name: str) -> bool:
    """Whether a Dependabot group with these rules takes ``name`` (dependabot-core's
    DependencyGroup#contains?): one of its ``patterns`` matches (every name does, when it has
    none) and none of its ``exclude-patterns`` does. ``*`` is the only wildcard and case is
    ignored (WildcardMatcher). ``update-types`` is not part of it: it only limits which of the
    group's updates go in its pull request."""

    def matches(pattern: str) -> bool:
        parts = (re.escape(part) for part in pattern.lower().split("*"))
        return re.fullmatch(".*".join(parts), name.lower()) is not None

    patterns = rules.get("patterns")
    if patterns is not None and not any(matches(p) for p in patterns):
        return False
    return not any(matches(p) for p in rules.get("exclude-patterns", []))


def test_a_playwright_bump_comes_in_its_own_dependabot_pull_request() -> None:
    """A Playwright bump needs the E2E image's tag and digest moved with it, so all three of its
    packages (apps/e2e's @playwright/test and the playwright it installs, apps/site's
    playwright-core) come in Playwright's group and in no other npm group. Dependabot puts a
    dependency in "the first group that it matches" (docs.github.com, Dependabot options
    reference) when it opens pull requests, so the group comes before npm-minor; but when it
    refreshes npm-minor's open pull request it takes every dependency npm-minor matches
    (dependabot-core, RefreshGroupUpdatePullRequest), so npm-minor excludes them too. Then a red
    Playwright bump does not hold back every other npm update."""
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    [npm] = [u for u in config["updates"] if u["package-ecosystem"] == "npm"]
    groups = npm["groups"]
    # in_group reads these rules only (no dependency-type, applies-to...).
    assert all(
        set(rules) <= {"patterns", "exclude-patterns", "update-types"} for rules in groups.values()
    ), groups
    holders = {p: [g for g, rules in groups.items() if in_group(rules, p)] for p in PACKAGES}
    assert holders == {p: ["playwright"] for p in PACKAGES}, holders
    assert set(PACKAGES) <= set(groups["playwright"]["patterns"]), groups["playwright"]
    names = list(groups)
    assert names.index("playwright") < names.index("npm-minor"), names


def test_a_playwright_package_outside_its_group_is_caught() -> None:
    """The check itself, on dependabot.yml as #244 left it: playwright-core matched npm-minor
    only, and npm-minor, which has no patterns, matched all three. Refreshing npm-minor on #244's
    commit, Dependabot put @playwright/test and playwright-core in it with the rest (#247)."""
    old = {
        "playwright": {"patterns": ["@playwright/test", "playwright"]},
        "npm-minor": {"update-types": ["minor", "patch"]},
    }
    assert not in_group(old["playwright"], "playwright-core")
    assert all(in_group(old["npm-minor"], p) for p in PACKAGES)
    assert not in_group({"patterns": ["playwright"]}, "playwright-core")
    assert in_group({"patterns": ["@PLAYWRIGHT/*"]}, "@playwright/test")
    assert not in_group({"patterns": ["*"], "exclude-patterns": ["playwright*"]}, "playwright")
    assert in_group({"update-types": ["minor"], "exclude-patterns": ["playwright*"]}, "vite")


def test_the_test_apis_output_stays_out_of_the_public_log() -> None:
    """playwright.config.ts writes the test API's output to e2e-api.log only when CI is set; the
    job sets it itself, and reads that file only through scripts/app-log-summary.sh (#202)."""
    job = flow()["jobs"]["e2e"]
    assert job["env"]["CI"] == "true"
    config = (ROOT / "apps" / "e2e" / "playwright.config.ts").read_text(encoding="utf-8")
    assert "const CI = Boolean(process.env.CI)" in config
    assert "serve.py > e2e-api.log 2>&1'" in config
    reads = [r for r in runs(job) if "e2e-api.log" in r]
    assert reads == ["sh scripts/app-log-summary.sh e2e-api.log"]
