"""CI runs the backend tests in shards on separate runners (docs/11f §1.7, CI-SPEED).

What these tests hold ci.yml to: every test runs in exactly one shard, the same test always in
the same shard; the tests that assert a wall-clock bound run alone in the "timing" shard; the
job named "Backend (lint, types, tests)" fails unless every backend job passed, and fails when
any shard's coverage data is missing or unreadable, before it combines them and applies the 80%
gate. The workflow's own steps run here in bash with ``uv`` stubbed, as test_perf_gate.py does.
"""

from __future__ import annotations

import ast
import json
import os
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
CLOCKS = {"monotonic", "perf_counter"}
ANY_CLOCK = {
    ("time", "monotonic"),
    ("time", "perf_counter"),
    ("time", "time"),
    ("datetime", "now"),
    ("datetime", "utcnow"),
}

# Tests that read a clock (see clock_readers) but assert no wall-clock bound a slow runner could
# break, so they stay in the duration-balanced shards. Every other one is marked "timing".
_FAR = "a deadline BREAKEVEN_BUDGET_S (60 s) away, which the test never comes near"
_OLD = "the clock dates a cached answer in the past (_answer_is_old)"
_DAYS = "compares a date with now, with a margin of hours or days"
CLOCK_WITHOUT_BOUND = {
    "test_connection_budget.py": {
        "test_3a_3_the_api_stays_inside_its_budget_while_it_serves_and_queues_at_once": (
            "elapsed only appears in a failure message; the wait for closed connections "
            "asserts nothing"
        ),
    },
    "test_deploy_report_job.py": {
        "test_plan_says_why_there_is_no_day_rate": _FAR,
        "test_plan_present_is_a_730_hour_month_of_the_bill_period": _FAR,
        "test_planner_past_the_report_timeout_saves_a_timeout": "a stop time already past",
    },
    "test_azure.py": {"test_certificate_and_key_must_match": _DAYS},
    "test_data_deletion.py": {
        "test_workspace_deletion_waits_for_the_grace_period_and_can_be_cancelled": _DAYS,
    },
    "test_digitalocean_oauth.py": {
        "test_sign_in_connects_and_loads_costs": _DAYS,
        "test_renewal_before_expiry": _DAYS,
    },
    "test_mfa_policy.py": {
        "test_3a_3_when_workos_fails_an_old_no_factor_answer_still_denies": _OLD,
        "test_3a_3_a_removed_factor_is_never_vouched_for_by_an_old_answer": _OLD,
        "test_3a_3_workos_refusing_our_key_fails_closed_and_logs_an_error": _OLD,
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
    """Run a workflow step's script in bash as Actions does, with ``uv`` stubbed."""
    stubs = cwd / "bin"
    stubs.mkdir(parents=True, exist_ok=True)
    (stubs / "uv").write_text(uv, encoding="utf-8", newline="\n")
    (stubs / "uv").chmod(0o755)
    bash = shutil.which("bash")
    assert bash, "bash runs the workflow's steps"
    path = os.pathsep.join([str(stubs), str(Path(sys.executable).parent), os.environ["PATH"]])
    # Not this run's own coverage settings (a shard sets COVERAGE_FILE): the step's job has none.
    clean = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}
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


def test_shards_split_by_recorded_durations_and_leave_the_timing_tests_out(
    tmp_path: Path,
) -> None:
    args = shard_args("2", tmp_path)
    assert args[:2] == ["run", "pytest"]
    assert args[args.index("-m") : args.index("-m") + 2] == ["-m", "not timing"]
    for flag, value in (
        ("--splits", "4"),
        ("--group", "2"),
        ("--splitting-algorithm", "least_duration"),
        ("--durations-path", ".test_durations"),
    ):
        assert args[args.index(flag) + 1] == value
    assert {"--cov=cloudoptics", "--cov=cur_fixture", "--cov-report="} <= set(args)
    assert "--ignore=apps/api/tests/test_judge_d.py" in args
    # The gate is applied once, to the combined data, never to one shard's part.
    assert not [a for a in args if a.startswith("--cov-fail-under")]


def test_the_timing_shard_runs_only_the_timing_tests(tmp_path: Path) -> None:
    args = shard_args("timing", tmp_path)
    assert args[args.index("-m") + 1] == "timing"
    assert not {"--splits", "--group"} & set(args)
    assert {"--cov=cloudoptics", "--cov=cur_fixture", "--cov-report="} <= set(args)
    assert "--ignore=apps/api/tests/test_judge_d.py" in args


def test_each_shard_uploads_its_coverage_data_file_and_nothing_else() -> None:
    jobs = flow()["jobs"]
    tests = jobs["backend-tests"]
    data = step(tests, "Tests in this shard")["env"]["COVERAGE_FILE"]
    assert data == "coverage-data/coverage-${{ matrix.shard }}"
    [upload] = [s for s in tests["steps"] if "upload-artifact" in s.get("uses", "")]
    assert upload["with"]["path"] == data
    assert upload["with"]["name"] == "backend-coverage-${{ matrix.shard }}"
    assert upload["with"]["if-no-files-found"] == "error"
    assert "include-hidden-files" not in upload["with"]
    [download] = [s for s in jobs["backend"]["steps"] if "download-artifact" in s.get("uses", "")]
    assert download["with"] == {
        "pattern": "backend-coverage-*",
        "path": "coverage-data",
        "merge-multiple": True,
    }


def test_judge_d_runs_in_its_own_job_with_all_its_examples() -> None:
    job = flow()["jobs"]["backend-judge-d"]
    [run] = [s for s in job["steps"] if "test_judge_d.py" in s.get("run", "")]
    assert run["env"] == {"HYPOTHESIS_PROFILE": "judge_d"}
    assert job["timeout-minutes"] == 15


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


def combine(tmp_path: Path, shards: dict[str, Any]) -> subprocess.CompletedProcess[str]:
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
    return run_step(script, {"SHARDS": job["env"]["SHARDS"]}, tmp_path, UV_RUNS)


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
        ({}, "::error::coverage-data/coverage-3 holds no coverage data"),
    ],
    ids=["missing", "empty", "unreadable", "no-files"],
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


def _is_timing_mark(node: ast.expr) -> bool:
    return ast.unparse(node) in ("pytest.mark.timing", "mark.timing")


def _module_marked(tree: ast.Module) -> bool:
    for st in tree.body:
        if isinstance(st, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in st.targets
        ):
            values = st.value.elts if isinstance(st.value, ast.List) else [st.value]
            return any(_is_timing_mark(v) for v in values)
    return False


def _reads_clock(node: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "time"
        and n.func.attr in CLOCKS
        for n in ast.walk(node)
    )


def _is_any_clock(node: ast.AST) -> bool:
    """A call that reads the time of day or an elapsed-time clock."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and (node.func.value.id, node.func.attr) in ANY_CLOCK
    )


def _bounds_a_clock(test: ast.AST) -> bool:
    """An assert that orders (<, <=, >, >=) a clock reading, or a name assigned from one."""
    from_clock = {
        t.id
        for n in ast.walk(test)
        if isinstance(n, ast.Assign) and any(_is_any_clock(c) for c in ast.walk(n.value))
        for t in n.targets
        if isinstance(t, ast.Name)
    }
    order = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
    return any(
        _is_any_clock(c) or (isinstance(c, ast.Name) and c.id in from_clock)
        for a in ast.walk(test)
        if isinstance(a, ast.Assert)
        for cmp in ast.walk(a.test)
        if isinstance(cmp, ast.Compare) and any(isinstance(o, order) for o in cmp.ops)
        for c in ast.walk(cmp)
    )


def clock_readers() -> dict[str, bool]:
    """Every test that calls time.monotonic() or time.perf_counter(), itself or through a
    function of its own module, or asserts an order on a clock reading (``datetime.now()`` too),
    and whether it is marked "timing"."""
    found: dict[str, bool] = {}
    for folder in TEST_DIRS:
        for path in sorted(folder.glob("test_*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            helpers = {
                f.name
                for f in tree.body
                if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef) and _reads_clock(f)
            }
            module = _module_marked(tree)
            funcs = [
                f
                for f in ast.walk(tree)
                if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef)
                and f.name.startswith("test_")
            ]
            for f in funcs:
                calls = {
                    n.func.id
                    for n in ast.walk(f)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                }
                if _reads_clock(f) or calls & helpers or _bounds_a_clock(f):
                    marked = module or any(_is_timing_mark(d) for d in f.decorator_list)
                    found[f"{path.name}::{f.name}"] = marked
    return found


def test_every_test_that_times_itself_runs_in_the_timing_shard() -> None:
    readers = clock_readers()
    unmarked = sorted(t for t, marked in readers.items() if not marked)
    exempt = sorted(f"{f}::{t}" for f, tests in CLOCK_WITHOUT_BOUND.items() for t in tests)
    missing = [t for t in unmarked if t not in exempt]
    assert not missing, (
        "these tests time themselves: mark them @pytest.mark.timing (run alone in CI) or, "
        "if they assert no bound, list them in CLOCK_WITHOUT_BOUND with the reason:\n"
        + "\n".join(missing)
    )
    # No stale exemptions: each one still reads the clock and is not marked.
    assert exempt == unmarked
    # The guard sees module and function marks.
    assert readers["test_sign_in_lock.py::" + next(iter(SIGN_IN_LOCK_BOUND))]
    assert readers["test_costmap_costs.py::test_compute_costs_5000_nodes_200k_lines_under_budget"]


SIGN_IN_LOCK_BOUND = {
    "test_3a_3_one_users_parallel_requests_no_longer_wait_on_each_other_or_others"
}
