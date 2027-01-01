"""CI runs the backend tests in shards on separate runners (docs/11f §1.7, CI-SPEED).

What these tests hold ci.yml to: every test runs in exactly one shard, the same test always in
the same shard; the tests that assert a wall-clock bound run alone in the "timing" shard; the
job named "Backend (lint, types, tests)" fails unless every backend job passed, and fails when
any shard's coverage data is missing or unreadable or cannot be combined, before it applies the
80% gate; every shard requires its database (CLOUDOPTICS_REQUIRE_DB=1), so none can skip the
database tests. The workflow's own steps run here in bash with ``uv`` stubbed, as
test_perf_gate.py does.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from coverage import Coverage, CoverageData

ROOT = Path(__file__).resolve().parents[3]
CI = ROOT / ".github" / "workflows" / "ci.yml"
CHECK = "Backend (lint, types, tests)"
TEST_DIRS = (ROOT / "apps/api/tests", ROOT / "tools/cur-fixture/tests")
BACKEND_JOBS = ("backend-lint", "backend-tests", "backend-judge-d", "backend")

# Tests that read a clock (see clock_readers) but assert no wall-clock bound a slow runner could
# break, so they stay in the duration-balanced shards. Every other one is marked "timing".
_FAR = "a deadline BREAKEVEN_BUDGET_S (60 s) away, which the test never comes near"
_OLD = "the clock dates a cached answer in the past (_answer_is_old)"
_DAYS = "compares a date with now, with a margin of hours or days"
CLOCK_WITHOUT_BOUND = {
    "test_deploy_report_job.py": {
        "test_plan_says_why_there_is_no_day_rate": _FAR,
        "test_plan_present_is_a_730_hour_month_of_the_bill_period": _FAR,
        "test_planner_past_the_report_timeout_saves_a_timeout": "a stop time already past",
    },
    "test_azure.py": {"test_certificate_and_key_must_match": _DAYS},
    "test_billing_routes.py": {"test_naira_annual_price_is_locked_for_twelve_months": _DAYS},
    "test_data_deletion.py": {
        "test_workspace_deletion_waits_for_the_grace_period_and_can_be_cancelled": _DAYS,
    },
    "test_digitalocean_oauth.py": {
        "test_sign_in_connects_and_loads_costs": _DAYS,
        "test_renewal_before_expiry": _DAYS,
    },
    "test_jira_issues.py": {
        # A lower bound from a time read before the call, which a slow runner cannot break.
        "test_a_429_on_create_is_not_sent_again_on_its_own": (
            "not_before at least Retry-After (120 s) past a time read first; the test never "
            "comes near the 120 s it then waits"
        ),
        "test_a_renewal_rate_limited_too_often_fails": (
            "not_before at least Retry-After (1 s) past a time read first, a lower bound"
        ),
    },
    "test_mfa_policy.py": {
        # No lookup timeout to beat: the fake WorkOS refuses at once (401/403).
        "test_3a_3_workos_refusing_our_key_fails_closed_and_logs_an_error": _OLD,
    },
    "test_deploy_report_locks.py": {
        "test_retention_never_cascades_away_a_report_inserted_meanwhile": (
            "asyncio.wait(timeout=2.0) only gives retention a chance to run before the report "
            "inserts its row; on a slow runner retention runs later and the test passes without "
            "showing the race, it cannot fail"
        ),
    },
}


def flow() -> dict[str, Any]:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def step(job: dict[str, Any], name: str) -> dict[str, Any]:
    [found] = [s for s in job["steps"] if s.get("name", "").startswith(name)]
    return found


def run_step(
    script: str, env: dict[str, str], cwd: Path, uv: str
) -> subprocess.CompletedProcess[str]:
    """Run a workflow step's script as Actions runs it under ``shell: bash`` (``bash --noprofile
    --norc -eo pipefail {0}``; every backend job sets that shell), with ``uv`` stubbed."""
    stubs = cwd / "bin"
    stubs.mkdir(parents=True, exist_ok=True)
    (stubs / "uv").write_text(uv, encoding="utf-8", newline="\n")
    (stubs / "uv").chmod(0o755)
    bash = shutil.which("bash")
    assert bash, "bash runs the workflow's steps"
    path = os.pathsep.join([str(stubs), str(Path(sys.executable).parent), os.environ["PATH"]])
    # Not this run's own coverage or app settings (a shard sets COVERAGE_FILE and
    # CLOUDOPTICS_REQUIRE_DB): the step sees only what its job gives it.
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("COVERAGE_", "CLOUDOPTICS_"))}
    return subprocess.run(  # noqa: S603 - the workflow's own step, uv stubbed
        [bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env={**clean, **env, "PATH": path},
        capture_output=True,
        text=True,
        timeout=120,
        cwd=cwd,
    )


# `uv run X ...` runs X from this interpreter's environment (coverage, python).
UV_RUNS = '#!/bin/sh\n[ "$1" = run ] && shift\nexec "$@"\n'
# `uv ...` writes its arguments, one per line, to $LOG.
UV_LOGS = '#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done >> "$LOG"\n'
# `uv ...` fails, as a failing check would.
UV_FAILS = "#!/bin/sh\nexit 1\n"
# As UV_RUNS, except that `uv run coverage combine` fails (after the shards' data was read).
UV_COMBINE_FAILS = (
    '#!/bin/sh\n[ "$1" = run ] && shift\n'
    'if [ "$1 $2" = "coverage combine" ]; then echo "combine failed (stub)" >&2; exit 1; fi\n'
    'exec "$@"\n'
)
# `uv ...` writes the CLOUDOPTICS_REQUIRE_DB it was given ("unset" if none) to $LOG.
UV_REQUIRE_DB = '#!/bin/sh\nprintf "%s\\n" "${CLOUDOPTICS_REQUIRE_DB-unset}" >> "$LOG"\n'


# --- the check's name and what it waits for --------------------------------------------------


def test_the_backend_check_keeps_its_name_and_waits_for_every_backend_job() -> None:
    jobs = flow()["jobs"]
    names = [job.get("name", job_id) for job_id, job in jobs.items()]
    assert names.count(CHECK) == 1 and len(set(names)) == len(names)
    check = jobs["backend"]
    assert check["name"] == CHECK
    # Never skipped: a job skipped by a condition counts as passed for a required check.
    assert check["if"] == "${{ always() }}"
    assert sorted(check["needs"]) == sorted(j for j in jobs if j.startswith("backend-"))
    assert sorted(check["needs"]) == ["backend-judge-d", "backend-lint", "backend-tests"]
    assert check["timeout-minutes"] <= 10
    # The result check comes first, before anything that could hang on a cancelled run.
    assert check["steps"][0]["name"] == "Every backend job passed"


def test_the_backend_check_fails_unless_every_backend_job_succeeded(tmp_path: Path) -> None:
    check = flow()["jobs"]["backend"]
    results = step(check, "Every backend job passed")
    env = results["env"]
    # One variable per job it waits for, each that job's result.
    assert sorted(env.values()) == sorted(f"${{{{ needs.{j}.result }}}}" for j in check["needs"])
    passed = dict.fromkeys(env, "success")
    done = run_step(results["run"], passed, tmp_path, UV_LOGS)
    assert done.returncode == 0, done.stdout + done.stderr
    for var in env:
        for result in ("failure", "cancelled", "skipped", ""):
            done = run_step(results["run"], {**passed, var: result}, tmp_path, UV_LOGS)
            assert done.returncode == 1, (var, result)
            assert f"::error::Backend job {var} ended '{result}'" in done.stdout


def test_no_backend_step_can_swallow_a_failure_or_be_skipped() -> None:
    """A failing command fails its step, its job and the check: nothing marks a failure as
    allowed (continue-on-error) or skips a step on a condition, and every step runs in bash
    with -e and pipefail."""
    jobs = flow()["jobs"]
    for job_id in BACKEND_JOBS:
        job = jobs[job_id]
        assert job["defaults"] == {"run": {"shell": "bash"}}, job_id
        assert "continue-on-error" not in job, job_id
        for s in job["steps"]:
            where = (job_id, s.get("name") or s.get("uses") or s.get("run"))
            assert "continue-on-error" not in s, where
            assert "if" not in s, where
            assert "shell" not in s, where
            assert not SWALLOWS.search(s.get("run", "")), where


# A tripwire for the usual ways a shell line lets a failing command pass (``cmd || true``,
# ``|| :``, ``|| echo ...``, ``set +e``, ``set +o pipefail``); the tests below that run each step
# with a failing command are the proof. A backend step that must react to a failure uses
# ``if ! cmd; then ...; exit 1; fi``.
SWALLOWS = re.compile(r"\|\||\bset\s+\+[a-z]*[eo]")


def test_the_tripwire_catches_the_usual_ways_round_a_failure() -> None:
    for line in (
        'uv run coverage combine --keep "${files[@]}" || true',
        "uv run mypy || :",
        "uv run pytest || echo failed",
        "uv run pytest || exit 0",
        "set +e",
        "set +o pipefail",
        "set +eo pipefail",
    ):
        assert SWALLOWS.search(line), line
    for line in ('if [ ! -s "$file" ]; then', "set -eo pipefail", "uv run coverage report"):
        assert not SWALLOWS.search(line), line


def failing_steps() -> list[tuple[str, dict[str, Any], dict[str, str]]]:
    """Each backend step that runs a check, with the env it needs."""
    jobs = flow()["jobs"]
    found: list[tuple[str, dict[str, Any], dict[str, str]]] = [
        ("lint", s, {}) for s in jobs["backend-lint"]["steps"] if "run" in s
    ]
    found += [("judge (d)", s, {}) for s in jobs["backend-judge-d"]["steps"] if "run" in s]
    tests = step(jobs["backend-tests"], "Tests in this shard")
    found += [(f"shard {n}", tests, {"SHARD": n, "SPLITS": "4"}) for n in ("2", "timing")]
    gate = step(jobs["backend"], "Coverage report (gate 80%)")
    found.append(("gate", gate, {"GITHUB_STEP_SUMMARY": os.devnull}))
    return found


def test_a_failing_check_fails_its_step(tmp_path: Path) -> None:
    """Each lint, type and audit command, each shard's pytest, judge (d) and the gate fail their
    step when the command fails: no ``|| true`` or other way round it."""
    steps = failing_steps()
    assert len(steps) == 11
    for i, (label, s, env) in enumerate(steps):
        done = run_step(s["run"], env, tmp_path / str(i), UV_FAILS)
        assert done.returncode != 0, (label, s["run"])
    # The combine step too, with every shard's data present.
    done = combine(tmp_path / "combine", every_shard(), uv=UV_FAILS)
    assert done.returncode != 0
    assert not (tmp_path / "combine" / ".coverage").exists()


def test_a_failing_combine_fails_its_step(tmp_path: Path) -> None:
    """Every shard's data is there and readable, and then ``coverage combine`` itself fails: the
    step fails (with UV_FAILS above the reader fails first, so that test alone would let a
    ``|| true`` after the combine through)."""
    done = combine(tmp_path, every_shard(), uv=UV_COMBINE_FAILS)
    assert "combine failed (stub)" in done.stderr, done.stdout + done.stderr
    assert done.returncode != 0


# --- the shards --------------------------------------------------------------------------------


def shard_args(shard: str, tmp_path: Path) -> list[str]:
    job = flow()["jobs"]["backend-tests"]
    tests = step(job, "Tests in this shard")
    log = tmp_path / f"uv-{shard}.log"
    env = {"SHARD": shard, "SPLITS": job["env"]["SPLITS"], "LOG": str(log)}
    done = run_step(tests["run"], env, tmp_path, UV_LOGS)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (tmp_path / "coverage-data").is_dir()
    return log.read_text(encoding="utf-8").splitlines()


def test_the_matrix_lists_every_shard_and_the_backend_check_expects_each_one() -> None:
    jobs = flow()["jobs"]
    tests = jobs["backend-tests"]
    splits = int(tests["env"]["SPLITS"])
    shards = [str(s) for s in tests["strategy"]["matrix"]["shard"]]
    assert shards == [*(str(n) for n in range(1, splits + 1)), "timing"]
    assert jobs["backend"]["env"]["SHARDS"].split() == shards
    # Every shard runs to the end, so one run shows every failing test.
    assert tests["strategy"]["fail-fast"] is False
    assert tests["timeout-minutes"] <= 15
    assert tests["services"]["postgres"]["image"] == "postgres:16"


# Every shard: coverage data only (the gate is applied once, to the combined data, never to one
# shard's part), and judge (d) runs in its own job. Nothing else narrows what a shard runs.
EVERY_SHARD = [
    "run",
    "pytest",
    "--cov=cloudoptics",
    "--cov=cur_fixture",
    "--cov-report=",
    "--ignore=apps/api/tests/test_judge_d.py",
]


def test_shards_split_by_recorded_durations_and_leave_the_timing_tests_out(
    tmp_path: Path,
) -> None:
    for group in ("1", "4"):
        assert shard_args(group, tmp_path / group) == [
            *EVERY_SHARD,
            *("-m", "not timing", "--splits", "4", "--group", group),
            *("--splitting-algorithm", "least_duration", "--durations-path", ".test_durations"),
        ]


def test_the_timing_shard_runs_only_the_timing_tests(tmp_path: Path) -> None:
    assert shard_args("timing", tmp_path) == [*EVERY_SHARD, "-m", "timing"]


def test_each_shard_uploads_its_coverage_data_file_and_nothing_else() -> None:
    jobs = flow()["jobs"]
    tests = jobs["backend-tests"]
    data = step(tests, "Tests in this shard")["env"]["COVERAGE_FILE"]
    assert data == "coverage-data/coverage-${{ matrix.shard }}"
    [upload] = [s for s in tests["steps"] if "upload-artifact" in s.get("uses", "")]
    assert upload["with"]["path"] == data
    assert upload["with"]["name"] == "backend-coverage-${{ matrix.shard }}"
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["retention-days"] == 7
    assert "include-hidden-files" not in upload["with"]
    [download] = [s for s in jobs["backend"]["steps"] if "download-artifact" in s.get("uses", "")]
    assert download["with"] == {
        "pattern": "backend-coverage-*",
        "path": "coverage-data",
        "merge-multiple": True,
    }


def test_every_shard_requires_its_database(tmp_path: Path) -> None:
    """Each shard's pytest runs with CLOUDOPTICS_REQUIRE_DB=1, which the shards' job sets: a shard
    that cannot reach PostgreSQL then fails instead of skipping every database test
    (conftest.py's ``database`` fixture). The step runs with its job's env and its own, as
    Actions composes them, and nothing else from this run."""
    conftest = (ROOT / "apps/api/tests/conftest.py").read_text(encoding="utf-8")
    assert 'if os.environ.get("CLOUDOPTICS_REQUIRE_DB") == "1":\n            raise' in conftest
    job = flow()["jobs"]["backend-tests"]
    assert job["env"]["CLOUDOPTICS_REQUIRE_DB"] == "1"
    tests = step(job, "Tests in this shard")
    for shard in (str(s) for s in job["strategy"]["matrix"]["shard"]):
        log = tmp_path / f"require-db-{shard}.log"
        env = {**job["env"], **tests["env"], "SHARD": shard, "LOG": str(log)}
        done = run_step(tests["run"], env, tmp_path / shard, UV_REQUIRE_DB)
        assert done.returncode == 0, done.stdout + done.stderr
        assert log.read_text(encoding="utf-8").splitlines() == ["1"], shard


FIXTURES = "apps/web/src/api/__fixtures__"
UNCHANGED = "Committed web fixtures unchanged by the tests"


def git_repo(root: Path) -> Any:
    """A git repository at ``root`` with its own settings (no signing, no line-ending change),
    and a function that runs git in it."""

    def git(*args: str) -> str:
        done = subprocess.run(  # noqa: S603 - git on a temporary repository
            ["git", *args],  # noqa: S607
            cwd=root,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            },
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout

    root.mkdir(parents=True)
    git("init", "-q")
    git("config", "commit.gpgsign", "false")
    git("config", "core.autocrlf", "false")
    return git


def test_a_test_that_changes_a_committed_web_fixture_fails_its_shard(tmp_path: Path) -> None:
    """The web tests read the fixtures committed under apps/web/src/api/__fixtures__; API tests
    that write fixtures of their own write to a copy. Right after its tests, every shard fails
    when one of those files changed or a new one appeared there, and names it: every shard,
    since the recorded durations decide which one a writing test lands in."""
    job = flow()["jobs"]["backend-tests"]
    names = [s.get("name", "") for s in job["steps"]]
    tests = step(job, "Tests in this shard")
    assert names.index(UNCHANGED) == names.index(tests["name"]) + 1
    script = step(job, UNCHANGED)["run"]
    repo = tmp_path / "repo"
    git = git_repo(repo)
    fixture = repo / FIXTURES / "tenant.dayrate.json"
    fixture.parent.mkdir(parents=True)
    fixture.write_text('{"weeklyReview": false}\n', encoding="utf-8", newline="\n")
    (repo / "README.md").write_text("one\n", encoding="utf-8", newline="\n")
    git("add", "-A")
    git("commit", "-q", "-m", "fixtures")

    def check() -> subprocess.CompletedProcess[str]:
        return run_step(script, {}, repo, UV_FAILS)

    done = check()
    assert done.returncode == 0, done.stdout + done.stderr
    # A change elsewhere in the tree is not this step's business.
    (repo / "README.md").write_text("two\n", encoding="utf-8", newline="\n")
    assert check().returncode == 0
    fixture.write_text('{"weeklyReview": true}\n', encoding="utf-8", newline="\n")
    done = check()
    assert done.returncode != 0
    assert "::error::" in done.stdout and "tenant.dayrate.json" in done.stdout
    git("checkout", "--", FIXTURES)
    assert check().returncode == 0
    fixture.unlink()
    assert check().returncode != 0
    git("checkout", "--", FIXTURES)
    (fixture.parent / "tenant.new.json").write_text("{}\n", encoding="utf-8", newline="\n")
    done = check()
    assert done.returncode != 0
    assert "::error::" in done.stdout and "tenant.new.json" in done.stdout


def test_judge_d_runs_in_its_own_job_with_all_its_examples(tmp_path: Path) -> None:
    job = flow()["jobs"]["backend-judge-d"]
    [run] = [s for s in job["steps"] if "test_judge_d.py" in s.get("run", "")]
    assert run["env"] == {"HYPOTHESIS_PROFILE": "judge_d"}
    assert job["timeout-minutes"] == 15
    log = tmp_path / "uv.log"
    done = run_step(run["run"], {"LOG": str(log)}, tmp_path, UV_LOGS)
    assert done.returncode == 0, done.stdout + done.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        *("run", "pytest", "apps/api/tests/test_judge_d.py"),
        *("-p", "no:cacheprovider", "-o", "faulthandler_timeout=0"),
    ]


def test_lint_types_and_audits_run_once_beside_the_shards() -> None:
    jobs = flow()["jobs"]
    runs = [s.get("run", "") for s in jobs["backend-lint"]["steps"]]
    for command in ("ruff check", "ruff format --check", "mypy", "cfn-lint", "pip-audit"):
        assert sum(command in r for r in runs) == 1, command
        others = [j for j in jobs if j != "backend-lint"]
        assert not any(command in s.get("run", "") for j in others for s in jobs[j]["steps"])
    assert "needs" not in jobs["backend-lint"] and "needs" not in jobs["backend-tests"]


def test_every_action_in_every_workflow_is_pinned_to_a_commit() -> None:
    for workflow in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
        for job_id, job in jobs.items():
            for s in job.get("steps", []):
                if "uses" in s:
                    ref = s["uses"].rsplit("@", 1)[1]
                    assert len(ref) == 40 and set(ref) <= set("0123456789abcdef"), (
                        workflow.name,
                        job_id,
                        s["uses"],
                    )


# --- combining the shards' coverage ------------------------------------------------------------


def write_data(path: Path, files: dict[str, set[int]]) -> None:
    data = CoverageData(basename=str(path))
    data.add_lines({name: sorted(lines) for name, lines in files.items()})
    data.write()


def combine(
    tmp_path: Path, shards: dict[str, Any], uv: str = UV_RUNS
) -> subprocess.CompletedProcess[str]:
    """Run the combine step on coverage-data/ holding ``shards``: a dict of file names per
    shard, ``None`` for no file, or bytes for a file's raw content."""
    job = flow()["jobs"]["backend"]
    folder = tmp_path / "coverage-data"
    folder.mkdir(parents=True)
    for shard, files in shards.items():
        target = folder / f"coverage-{shard}"
        if isinstance(files, bytes):
            target.write_bytes(files)
        elif files is not None:
            write_data(target, files)
    script = step(job, "Combine the shards' coverage")["run"]
    return run_step(script, {"SHARDS": job["env"]["SHARDS"]}, tmp_path, uv)


def every_shard() -> dict[str, Any]:
    shards = flow()["jobs"]["backend"]["env"]["SHARDS"].split()
    return {s: {f"/src/m{s}.py": {1, 2}} for s in shards}


def test_the_combined_data_holds_every_shards_files(tmp_path: Path) -> None:
    shards = every_shard()
    done = combine(tmp_path, shards)
    assert done.returncode == 0, done.stdout + done.stderr
    combined = CoverageData(basename=str(tmp_path / ".coverage"))
    combined.read()
    assert sorted(Path(f).name for f in combined.measured_files()) == sorted(
        f"m{s}.py" for s in shards
    )


@pytest.mark.parametrize(
    ("broken", "message"),
    [
        (None, "::error::No coverage data from test shard 3"),
        (b"", "::error::No coverage data from test shard 3"),
        (b"not a coverage data file", "coverage-3"),  # the reader names the file
        ({}, "::error::coverage-data/coverage-3 holds no executed lines"),
        # pytest-cov lists every source file even when the shard ran no line of them.
        ({"/src/m3.py": set()}, "::error::coverage-data/coverage-3 holds no executed lines"),
    ],
    ids=["missing", "empty", "unreadable", "no-files", "nothing-ran"],
)
def test_a_missing_or_unreadable_shard_fails_before_any_report(
    tmp_path: Path, broken: Any, message: str
) -> None:
    done = combine(tmp_path, {**every_shard(), "3": broken})
    assert done.returncode != 0
    assert message in done.stdout + done.stderr
    assert not (tmp_path / ".coverage").exists()


def test_the_gate_and_its_report_run_on_the_combined_data() -> None:
    report = step(flow()["jobs"]["backend"], "Coverage report (gate 80%)")["run"]
    lines = report.splitlines()
    assert lines[0] == "uv run coverage report --fail-under=80"
    assert "coverage report --format=total --precision=2" in report


def test_coverage_maps_paths_to_this_checkout_and_has_no_gate_of_its_own() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
    coverage = config["coverage"]
    assert coverage["run"]["relative_files"] is True
    # A fail_under here would be applied by pytest-cov to each shard's part of the suite.
    assert "fail_under" not in coverage.get("report", {})
    for name, paths in coverage["paths"].items():
        assert (ROOT / paths[0]).is_dir(), name
        assert (ROOT / paths[0]).name == name
    assert set(coverage["paths"]) == {"cloudoptics", "cur_fixture"}


def test_combine_maps_paths_recorded_elsewhere_onto_this_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Data recorded in another checkout (a Linux runner's, a Windows machine's) combines onto
    the same files as this checkout's own relative paths, through [tool.coverage.paths]."""
    monkeypatch.chdir(ROOT)  # where the backend job combines and reports
    db = "apps/api/src/cloudoptics/platform/db.py"
    init = "tools/cur-fixture/src/cur_fixture/__init__.py"
    write_data(tmp_path / "here", {db: {1}})
    write_data(tmp_path / "runner", {f"/home/runner/work/app/app/{db}": {2}})
    write_data(tmp_path / "windows", {"C:\\work\\app\\" + init.replace("/", "\\"): {1}})
    cov = Coverage(config_file=str(ROOT / "pyproject.toml"), data_file=str(tmp_path / "all"))
    cov.combine([str(tmp_path / n) for n in ("here", "runner", "windows")], keep=True)
    data = cov.get_data()
    mapped = {Path(f).as_posix(): f for f in data.measured_files()}
    assert sorted(mapped) == [db, init]
    assert sorted(data.lines(mapped[db]) or []) == [1, 2]


# --- pytest-split: every test in exactly one shard, the same one each time --------------------


SAMPLE = {
    "test_a.py": "import pytest\n"
    + "".join(f"def test_a{i}():\n    pass\n" for i in range(6))
    + "@pytest.mark.timing\ndef test_a_bound():\n    pass\n",
    "test_b.py": "".join(f"def test_b{i}():\n    pass\n" for i in range(5)),
}
RECORDED = {f"test_a.py::test_a{i}": 0.1 * (i + 1) for i in range(6)} | {
    f"test_b.py::test_b{i}": 1.5
    for i in range(4)  # test_b4 is new: no recorded duration
}


def collect(project: Path, *args: str) -> list[str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    done = subprocess.run(  # noqa: S603 - pytest on a throwaway project
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "-c",
            str(project / "pytest.ini"),
            "--rootdir",
            str(project),
            *args,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        cwd=project,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return [line for line in done.stdout.splitlines() if "::" in line]


def test_pytest_split_runs_every_test_once_and_always_in_the_same_shard(tmp_path: Path) -> None:
    for name, text in SAMPLE.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    timing: a wall-clock bound\n", encoding="utf-8"
    )
    (tmp_path / ".test_durations").write_text(json.dumps(RECORDED), encoding="utf-8")
    everything = collect(tmp_path)
    assert len(everything) == 12

    def shard(group: int) -> list[str]:
        return collect(
            tmp_path,
            *("-m", "not timing", "--splits", "3", "--group", str(group)),
            *("--splitting-algorithm", "least_duration", "--durations-path", ".test_durations"),
        )

    groups = [shard(g) for g in (1, 2, 3)]
    timing = collect(tmp_path, "-m", "timing")
    ran = [t for g in [*groups, timing] for t in g]
    assert sorted(ran) == sorted(everything)  # each test once, none lost
    assert timing == ["test_a.py::test_a_bound"]
    # The new test (no recorded duration) runs, in one shard.
    assert sum("test_a.py::test_a_bound" in g for g in groups) == 0
    assert sum("test_b.py::test_b4" in g for g in groups) == 1
    # The same durations always give the same shards.
    assert [shard(g) for g in (1, 2, 3)] == groups
    assert all(groups)


def test_the_recorded_durations_are_committed() -> None:
    durations = json.loads((ROOT / ".test_durations").read_text(encoding="utf-8"))
    assert len(durations) > 1000
    assert all(isinstance(v, int | float) and v >= 0 for v in durations.values())
    assert all(k.startswith(("apps/api/tests/", "tools/cur-fixture/tests/")) for k in durations)


# --- the timing shard: tests that assert a wall-clock bound --------------------------------------

# Clocks, by the dotted name a call resolves to through its module's imports and aliases.
# process_time and thread_time count CPU seconds, which a slower runner stretches too;
# timeit.default_timer is perf_counter.
ELAPSED = {
    "time.monotonic",
    "time.monotonic_ns",
    "time.perf_counter",
    "time.perf_counter_ns",
    "time.process_time",
    "time.process_time_ns",
    "time.thread_time",
    "time.thread_time_ns",
    "timeit.default_timer",
}
ANY_CLOCK = ELAPSED | {
    "time.time",
    "time.time_ns",
    "datetime.datetime.now",
    "datetime.datetime.utcnow",
}
# asyncio waits given a fixed number of seconds: the position of the seconds argument (None when
# it is keyword-only), and its keyword. wait_for and timeout raise when they run out; wait returns
# the tasks still pending, which the test then checks. A wait under SHORT_WAIT_S is a bound a slow
# runner could break; a longer one guards against a hang.
WAITS: dict[str, tuple[int | None, str]] = {
    "asyncio.wait_for": (1, "timeout"),
    "asyncio.timeout": (0, "delay"),
    "asyncio.wait": (None, "timeout"),
}
SHORT_WAIT_S = 10
FUNCS = ast.FunctionDef | ast.AsyncFunctionDef

# Functions beside the tests that read a clock for a deadline far away: calling one times nothing.
HELPER_CLOCK_WITHOUT_BOUND = {
    "costmap_accounts.py": {"_run": "a discovery deadline DISCOVERY_DEADLINE_S (900 s) away"},
    "fake_digitalocean.py": {
        "authorize": "dates an OAuth code, which _exchange holds to 600 s",
        "_exchange": "refuses an OAuth code older than 600 s",
    },
}

# Tests the guard cannot see time themselves, marked by hand: the bound is held by the app or
# hangs on how threads are scheduled. Each must stay marked. MODULE stands for a module's mark.
MODULE = "(module)"
TIMING_BY_HAND = {
    "test_billing_change_outcomes.py": {
        "test_a_last_attempt_out_of_time_after_paystack_made_the_change_adopts_it": (
            "the app's time budget (billing outbox BUDGET, set to 1 s) must run out at the "
            "held answer of the last attempt"
        ),
        "test_a_create_paystack_commits_after_the_retry_looked_is_ended": (
            "the app's time budget (billing outbox BUDGET, set to 1 s) must run out at the "
            "held create, before Paystack commits it"
        ),
    },
    "test_billing_lifecycle.py": {
        "test_a_change_attempt_out_of_time_is_retried_and_reuses_what_it_made": (
            "the app's time budget (billing outbox BUDGET, set to 1 s) must run out at the "
            "held answer, after the calls made before it"
        ),
    },
    "test_health.py": {
        "test_3a_3_a_flood_of_readyz_calls_runs_one_query_a_second": (
            "the 50 calls must land inside READY_CACHE_S (0.5 s) and readyz's 1.5 s check"
        ),
    },
    "test_jira_oauth.py": {
        "test_a_removal_while_the_grant_is_being_saved_waits_and_then_ends_it": (
            "the removal is given up to 5 s (polled every 10 ms) to reach its lock wait before "
            "the save goes on; on a busy runner it may not, and the test then passes without "
            "showing the wait"
        ),
    },
    "test_perf_seed.py": {
        "test_3a_2c_one_connection_writes_every_cost_row_in_a_fixed_order_xl_first": (
            "threads paced by sleeps: a made month must wait for the slower writer "
            "(1 <= most_waiting), which depends on how the threads are scheduled"
        ),
    },
    "test_price_quota.py": {
        "test_two_jobs_fetching_at_once_stay_inside_the_accounts_bucket": (
            "the fake's wall-clock call times must stay inside AWS's bucket with 0.4 s of slack "
            "(JITTER_S) for the thread that makes each call"
        ),
        "test_the_limit_holds_across_two_processes": (
            "two processes' wall-clock call times must stay inside AWS's bucket with 0.4 s of "
            "slack (JITTER_S), and the two must overlap"
        ),
        "test_a_reservation_far_ahead_is_a_clock_that_moved_back": (
            "the wait the database hands back must fall within 0.1 s of the 3.2 s it reserved, "
            "less the round trip"
        ),
        "test_without_the_database_a_job_paces_itself_and_says_so": (
            "eleven takes of the job's own bucket must run within a few hundredths of a second, "
            "after a connect that fails"
        ),
    },
    "test_session_factory.py": {
        "test_3a_3_a_caller_that_waited_on_a_failed_renewal_gets_its_failure": (
            "the second caller is given 0.2 s to reach its wait on the renewal in progress "
            "before the renewal fails; on a busy runner it may arrive late and renew itself"
        ),
    },
}


def _timing_mark(node: ast.expr) -> bool:
    if isinstance(node, ast.Call):  # @pytest.mark.timing()
        node = node.func
    return ast.unparse(node) in ("pytest.mark.timing", "mark.timing")


def _pytestmark(body: list[ast.stmt]) -> bool:
    """Whether a module's or a class's ``pytestmark`` holds the timing mark."""
    for st in body:
        if isinstance(st, ast.Assign):
            targets, value = st.targets, st.value
        elif isinstance(st, ast.AnnAssign) and st.value is not None:
            targets, value = [st.target], st.value
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
            values = value.elts if isinstance(value, ast.List | ast.Tuple) else [value]
            return any(_timing_mark(v) for v in values)
    return False


class Names:
    """One module of a test folder: what its names resolve to (imports, ``clock = time.monotonic``,
    a clock as a default argument) and which of its functions read an elapsed-time clock:
    functions, nested functions, lambdas and methods, directly or through one another, and
    functions imported from the folder's other modules (``imported``, by module name)."""

    def __init__(
        self,
        tree: ast.Module,
        imported: dict[str, set[str]],
        exempt: frozenset[str] = frozenset(),
    ) -> None:
        self.names: dict[str, str] = {}
        self.helpers: set[str] = set()  # called by name
        self.methods: set[str] = set()  # called as obj.method()
        self.modules: dict[str, set[str]] = {}  # import helpers_module [as m]: m.helper()
        self.seconds = {  # WAIT_S = 2.0
            t.id: st.value.value
            for st in tree.body
            if isinstance(st, ast.Assign) and isinstance(st.value, ast.Constant)
            for t in st.targets
            if isinstance(t, ast.Name)
        }
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    local = a.asname or a.name.split(".")[0]
                    self.names[local] = a.name if a.asname else local
                    if a.name in imported:
                        self.modules[local] = imported[a.name]
            elif isinstance(n, ast.ImportFrom) and n.module:
                source = imported.get(n.module.rsplit(".", 1)[-1], set())
                for a in n.names:
                    self.names[a.asname or a.name] = f"{n.module}.{a.name}"
                    if a.name in source:
                        self.helpers.add(a.asname or a.name)
        in_classes = {id(f) for c in ast.walk(tree) if isinstance(c, ast.ClassDef) for f in c.body}
        bodies: list[tuple[str, ast.AST, bool]] = []  # name, body, is a method
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign) and len(n.targets) == 1:
                [target] = n.targets
                if isinstance(target, ast.Name):
                    if (clock := self.qualname(n.value)) in ANY_CLOCK:
                        self.names[target.id] = clock or ""
                    elif isinstance(n.value, ast.Lambda):
                        bodies.append((target.id, n.value, False))
            elif isinstance(n, FUNCS) and n.name not in exempt:
                bodies.append((n.name, n, id(n) in in_classes))
                args = n.args
                for arg, default in zip(
                    [*args.posonlyargs, *args.args][::-1], args.defaults[::-1], strict=False
                ):
                    if (clock := self.qualname(default)) in ANY_CLOCK:
                        self.names[arg.arg] = clock or ""
        changed = True
        while changed:
            changed = False
            for name, body, method in bodies:
                found = self.methods if method else self.helpers
                if name not in found and self.reads_elapsed(body):
                    found.add(name)
                    changed = True

    def qualname(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return self.names.get(node.id)
        if isinstance(node, ast.Attribute):
            base = self.qualname(node.value)
            return f"{base}.{node.attr}" if base else None
        return None

    def is_clock(self, node: ast.AST, kinds: set[str]) -> bool:
        if not isinstance(node, ast.Call):
            return False
        if self.qualname(node.func) in kinds:
            return True
        f = node.func  # loop.time(): the event loop's own (monotonic) clock
        return (
            isinstance(f, ast.Attribute)
            and f.attr == "time"
            and not node.args
            and "loop" in ast.unparse(f.value).lower()
        )

    def calls_helper(self, node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        f = node.func
        if isinstance(f, ast.Name):
            return f.id in self.helpers
        if isinstance(f, ast.Attribute):
            if isinstance(f.value, ast.Name) and f.value.id in self.modules:
                return f.attr in self.modules[f.value.id]
            return f.attr in self.methods
        return False

    def reads_elapsed(self, node: ast.AST) -> bool:
        return any(self.is_clock(n, ELAPSED) or self.calls_helper(n) for n in ast.walk(node))

    def bounds_a_clock(self, test: ast.AST) -> bool:
        """An assert that orders (<, <=, >, >=) a clock reading, or a name computed from one
        (``took = end - start``)."""
        assigns: list[tuple[list[ast.expr], ast.expr]] = []
        for n in ast.walk(test):
            if isinstance(n, ast.Assign):
                assigns.append((n.targets, n.value))
            elif isinstance(n, ast.AnnAssign | ast.AugAssign | ast.NamedExpr) and n.value:
                assigns.append(([n.target], n.value))
        from_clock: set[str] = set()

        def clocked(node: ast.AST) -> bool:
            return any(
                self.is_clock(c, ANY_CLOCK) or (isinstance(c, ast.Name) and c.id in from_clock)
                for c in ast.walk(node)
            )

        changed = True
        while changed:
            changed = False
            for targets, value in assigns:
                names = {t.id for t in targets if isinstance(t, ast.Name)} - from_clock
                if names and clocked(value):
                    from_clock |= names
                    changed = True
        order = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
        return any(
            clocked(cmp)
            for a in ast.walk(test)
            if isinstance(a, ast.Assert)
            for cmp in ast.walk(a.test)
            if isinstance(cmp, ast.Compare) and any(isinstance(o, order) for o in cmp.ops)
        )

    def waits_a_short_time(self, test: ast.AST) -> bool:
        """An asyncio wait given a short, fixed time: ``asyncio.wait_for(x, 0.5)``,
        ``asyncio.wait(tasks, timeout=0.5)``, or a module constant (``WAIT_S = 2.0``)."""
        for n in ast.walk(test):
            if isinstance(n, ast.Call) and (wait := WAITS.get(self.qualname(n.func) or "")):
                at, keyword = wait
                given = [k.value for k in n.keywords if k.arg == keyword]
                if at is not None and len(n.args) > at:
                    given.append(n.args[at])
                for g in given:
                    value = g.value if isinstance(g, ast.Constant) else None
                    if isinstance(g, ast.Name):
                        value = self.seconds.get(g.id)
                    if isinstance(value, bool) or not isinstance(value, int | float):
                        continue
                    if value < SHORT_WAIT_S:
                        return True
        return False

    def times_itself(self, test: ast.AST) -> bool:
        return (
            self.reads_elapsed(test) or self.bounds_a_clock(test) or self.waits_a_short_time(test)
        )


def _tests(body: list[ast.stmt], marked: bool) -> list[tuple[FUNCS, bool]]:
    """Every test function and method, and whether a mark on it, its class or its module puts it
    in the timing shard."""
    found: list[tuple[FUNCS, bool]] = []
    for st in body:
        if isinstance(st, ast.ClassDef):
            in_class = marked or any(_timing_mark(d) for d in st.decorator_list)
            found += _tests(st.body, in_class or _pytestmark(st.body))
        elif isinstance(st, FUNCS) and st.name.startswith("test_"):
            found.append((st, marked or any(_timing_mark(d) for d in st.decorator_list)))
    return found


def timing_survey() -> tuple[dict[str, bool], set[str]]:
    """Every test that times itself (see Names.times_itself) and whether it is marked "timing";
    and every timing mark the guard cannot account for that way (a marked test, or a marked
    module, with no test that times itself)."""
    paths = sorted(p for folder in TEST_DIRS for p in folder.glob("*.py"))
    trees = {p: ast.parse(p.read_text(encoding="utf-8")) for p in paths}
    # What each module offers the others: its functions that read a clock (one level deep).
    imported = {
        p.stem: {
            h
            for h in Names(tree, {}, frozenset(HELPER_CLOCK_WITHOUT_BOUND.get(p.name, {}))).helpers
            if not h.startswith("test_")
        }
        for p, tree in trees.items()
    }
    timed: dict[str, bool] = {}
    by_hand: set[str] = set()
    for path, tree in trees.items():
        if not path.name.startswith("test_"):
            continue
        names = Names(tree, imported, frozenset(HELPER_CLOCK_WITHOUT_BOUND.get(path.name, {})))
        module = _pytestmark(tree.body)
        timed_here = False
        for test, marked in _tests(tree.body, module):
            name = f"{path.name}::{test.name}"
            if names.times_itself(test):
                timed[name] = marked
                timed_here = True
            elif marked and not module:
                by_hand.add(name)
        if module and not timed_here:
            by_hand.add(f"{path.name}::{MODULE}")
    return timed, by_hand


def test_every_test_that_times_itself_runs_in_the_timing_shard() -> None:
    timed, by_hand = timing_survey()
    unmarked = sorted(t for t, marked in timed.items() if not marked)
    exempt = sorted(f"{f}::{t}" for f, tests in CLOCK_WITHOUT_BOUND.items() for t in tests)
    missing = [t for t in unmarked if t not in exempt]
    assert not missing, (
        "these tests time themselves: mark them @pytest.mark.timing (run alone in CI) or, "
        "if they assert no bound, list them in CLOCK_WITHOUT_BOUND with the reason:\n"
        + "\n".join(missing)
    )
    # No stale exemptions: each one still times itself and is not marked.
    assert exempt == unmarked
    # Every other timing mark is listed with its reason, and each listed one is still there.
    assert sorted(by_hand) == sorted(
        f"{f}::{t}" for f, tests in TIMING_BY_HAND.items() for t in tests
    )
    # Each helper exemption still names a function that reads a clock itself.
    for name, helpers in HELPER_CLOCK_WITHOUT_BOUND.items():
        tree = ast.parse((TEST_DIRS[0] / name).read_text(encoding="utf-8"))
        names = Names(tree, {})
        reading = {
            f.name
            for f in ast.walk(tree)
            if isinstance(f, FUNCS) and any(names.is_clock(n, ELAPSED) for n in ast.walk(f))
        }
        assert set(helpers) <= reading, name
    # The guard sees module and function marks.
    assert timed["test_sign_in_lock.py::" + next(iter(SIGN_IN_LOCK_BOUND))]
    assert timed["test_costmap_costs.py::test_compute_costs_5000_nodes_200k_lines_under_budget"]


SIGN_IN_LOCK_BOUND = {
    "test_3a_3_one_users_parallel_requests_no_longer_wait_on_each_other_or_others"
}


def times_itself(source: str) -> bool:
    """Whether the guard sees the one test in ``source`` time itself."""
    tree = ast.parse(source)
    [test] = [n for n in ast.walk(tree) if isinstance(n, FUNCS) and n.name.startswith("test_")]
    return Names(tree, {}).times_itself(test)


def bound(clock: str, imports: str) -> str:
    return f"{imports}\n\ndef test_x():\n    t = {clock}()\n    assert {clock}() - t < 1\n"


def waits(call: str, before: str = "") -> str:
    return (
        f"import asyncio\n{before}\nasync def test_x():\n"
        f"    task = asyncio.ensure_future(asyncio.sleep(0))\n"
        f"    done, pending = await {call}\n    assert not pending\n"
    )


@pytest.mark.parametrize(
    "source",
    [
        bound("time.process_time", "import time"),
        bound("time.process_time_ns", "import time"),
        bound("process_time", "from time import process_time"),
        bound("time.thread_time", "import time"),
        bound("time.thread_time_ns", "import time"),
        bound("thread_time", "from time import thread_time"),
        bound("timeit.default_timer", "import timeit"),
        bound("timer", "from timeit import default_timer as timer"),
        waits("asyncio.wait({task}, timeout=0.5)"),
        waits("asyncio.wait({task}, timeout=WAIT_S)", before="WAIT_S = 2.0\n"),
        waits("wait({task}, timeout=9.9)", before="from asyncio import wait\n"),
    ],
    ids=[
        "process_time",
        "process_time_ns",
        "from-time-import-process_time",
        "thread_time",
        "thread_time_ns",
        "from-time-import-thread_time",
        "timeit.default_timer",
        "default_timer-as-timer",
        "asyncio.wait-timeout",
        "asyncio.wait-module-constant",
        "from-asyncio-import-wait",
    ],
)
def test_the_guard_sees_cpu_clocks_timeit_and_asyncio_wait(source: str) -> None:
    assert times_itself(source), source


@pytest.mark.parametrize(
    "source",
    [
        waits("asyncio.wait({task})"),
        waits("asyncio.wait({task}, return_when=asyncio.FIRST_COMPLETED)"),
        waits("asyncio.wait({task}, timeout=30)"),
        waits("asyncio.wait({task}, timeout=None)"),
        "import time\n\ndef test_x():\n    time.sleep(0)\n",
    ],
    ids=["no-timeout", "return_when-only", "hang-guard-30s", "timeout-None", "sleep-only"],
)
def test_the_guard_leaves_waits_without_a_short_bound_alone(source: str) -> None:
    assert not times_itself(source), source
