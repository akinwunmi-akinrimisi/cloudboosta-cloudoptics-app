"""The CI performance gate (ADR-028 §4): plan-shape rules read the Index Cond and Filter of each
scan node, and the budget follows from the 2 s bar. Each rule has a case that passes and one
that must fail."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from cloudoptics.perf import gate as g
from cloudoptics.perf import workload

ROOT = Path(__file__).resolve().parents[3]

INDEX_TABLES = {
    "cost_daily_tenant_id_usage_date_idx": "cost_daily",
    "cost_daily_tenant_id_service_code_usage_date_idx": "cost_daily",
    "recommendation_pkey": "recommendation",
}
TENANT = "(tenant_id = (NULLIF(current_setting('app.tenant_id'::text, true), ''::text))::uuid)"
DATES = "(usage_date >= '2026-12-01'::date) AND (usage_date < '2027-01-01'::date)"


def scan(kind: str, **extra: Any) -> dict[str, Any]:
    node: dict[str, Any] = {"Node Type": kind}
    if kind in ("Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan"):
        node["Relation Name"] = "cost_daily"
    node.update(extra)
    return node


def agg(*children: dict[str, Any]) -> dict[str, Any]:
    return {"Node Type": "Aggregate", "Plans": list(children)}


def findings(plan: dict[str, Any]) -> list[str]:
    return [f.problem for f in g.shape_findings("summary", 0, plan, INDEX_TABLES)]


# --- reading expressions ------------------------------------------------------------------------


def test_conjuncts_split_only_top_level_and() -> None:
    expr = f"({TENANT} AND {DATES})"
    parts = g.conjuncts(expr)
    assert len(parts) == 3
    assert parts[0].startswith("(tenant_id =")
    # An AND inside a nested bracket or a quoted string is not a split point.
    assert g.conjuncts("((a = 1) AND ((b = 2) OR (c = 3)))") == ["(a = 1)", "((b = 2) OR (c = 3))"]
    assert g.conjuncts("((name = 'x AND y') AND (d = 1))") == ["(name = 'x AND y')", "(d = 1)"]
    assert g.conjuncts(None) == []


def test_columns_are_the_left_hand_side_of_each_condition() -> None:
    assert g.columns(f"({TENANT} AND {DATES})") == {"tenant_id", "usage_date"}
    assert g.columns("(c.usage_date <= '2026-12-24'::date)") == {"usage_date"}
    assert g.columns("(charge_category <> 'Tax'::text)") == {"charge_category"}
    # A column only on the right of the operator is not what the index is searched by.
    assert g.columns("('2026-12-01'::date <= usage_date)") == set()


# --- plan-shape rules -----------------------------------------------------------------------------


def test_3a_2_index_scan_with_workspace_and_dates_in_index_cond_passes() -> None:
    plan = agg(scan("Index Scan", **{"Index Cond": f"({TENANT} AND {DATES})"}))
    assert findings(plan) == []


def test_seq_scan_on_cost_daily_fails() -> None:
    plan = agg(scan("Seq Scan", Filter=f"({TENANT} AND {DATES})"))
    assert findings(plan) == ["reads the whole table"]


def test_workspace_only_in_filter_fails() -> None:
    plan = agg(scan("Index Scan", **{"Index Cond": f"({DATES})", "Filter": TENANT}))
    assert findings(plan) == ["workspace not in Index Cond"]


def test_dates_only_in_filter_fail() -> None:
    """The service index found by workspace alone reads all 13 months to keep one."""
    plan = agg(
        scan(
            "Index Scan",
            **{"Index Cond": f"({TENANT} AND (service_code = 'AmazonEC2'::text))",
               "Filter": f"({DATES})"},
        )
    )  # fmt: skip
    assert findings(plan) == ["usage_date only in Filter"]


def test_other_filters_are_allowed() -> None:
    plan = agg(
        scan(
            "Index Only Scan",
            **{"Index Cond": f"({TENANT} AND {DATES})", "Filter": "(charge_category <> 'Tax')"},
        )
    )
    assert findings(plan) == []


def test_bitmap_index_scan_is_checked_through_its_index_name() -> None:
    good = {
        "Node Type": "Bitmap Index Scan",
        "Index Name": "cost_daily_tenant_id_usage_date_idx",
        "Index Cond": f"({TENANT} AND {DATES})",
    }
    heap = scan("Bitmap Heap Scan", **{"Recheck Cond": f"({TENANT} AND {DATES})"})
    assert findings(agg({**heap, "Plans": [good]})) == []
    bad = {**good, "Index Cond": f"({DATES})"}
    assert findings(agg({**heap, "Plans": [bad]})) == ["workspace not in Index Cond"]


def test_dates_filtered_above_a_bitmap_index_scan_fail() -> None:
    """A bitmap scan's leftover conditions are the Bitmap Heap Scan's Filter: the dates there
    mean the index read every day of the workspace."""
    tenant_only = {
        "Node Type": "Bitmap Index Scan",
        "Index Name": "cost_daily_tenant_id_usage_date_idx",
        "Index Cond": TENANT,
    }
    heap = scan("Bitmap Heap Scan", **{"Recheck Cond": TENANT, "Filter": f"({DATES})"})
    assert findings(agg({**heap, "Plans": [tenant_only]})) == ["usage_date only in Filter"]
    # Under a BitmapAnd, any index that holds the dates is enough.
    dated = {**tenant_only, "Index Cond": f"({TENANT} AND {DATES})"}
    both = {"Node Type": "BitmapAnd", "Plans": [tenant_only, dated]}
    assert findings(agg({**heap, "Plans": [both]})) == []


def test_workspace_rechecked_on_every_row_fails() -> None:
    """Under row-level security the workspace is current_setting(...)::uuid: in a Filter it is
    worked out again for every row (10 us a row on the 3x dataset, ADR-028 §6). An OR of two
    date ranges puts it there under a BitmapOr."""
    arm = {
        "Node Type": "Bitmap Index Scan",
        "Index Name": "cost_daily_tenant_id_usage_date_idx",
        "Index Cond": f"({TENANT} AND {DATES})",
    }
    heap = scan("Bitmap Heap Scan", **{"Recheck Cond": f"(({TENANT} AND {DATES}) OR ({TENANT}))",
                                         "Filter": TENANT})  # fmt: skip
    either = {"Node Type": "BitmapOr", "Plans": [arm, arm]}
    assert findings(agg({**heap, "Plans": [either]})) == ["workspace checked on every row"]
    single = scan("Bitmap Heap Scan", **{"Recheck Cond": f"({TENANT} AND {DATES})"})
    assert findings(agg({**single, "Plans": [arm]})) == []


def test_a_sort_or_hash_that_went_to_disk_fails() -> None:
    """Past work_mem (4 MB) a sort or a hash table is written to temporary files: the largest
    workspace's changes and monthly charges took seconds that way (ADR-028 §6)."""
    under = scan("Index Scan", **{"Index Cond": f"({TENANT} AND {DATES})"})
    on_disk = {"Node Type": "Sort", "Sort Method": "external merge", "Sort Space Type": "Disk",
               "Sort Space Used": 20392, "Plans": [under]}  # fmt: skip
    assert findings(agg(on_disk)) == ["sorted on disk"]
    in_memory = {**on_disk, "Sort Method": "quicksort", "Sort Space Type": "Memory"}
    assert findings(agg(in_memory)) == []
    hashed = {"Node Type": "Aggregate", "Strategy": "Hashed", "Plans": [under]}
    assert findings({**hashed, "HashAgg Batches": 5, "Disk Usage": 9000}) == ["hashed on disk"]
    assert findings({**hashed, "HashAgg Batches": 1, "Disk Usage": 0}) == []
    assert findings({"Node Type": "Aggregate", "Strategy": "Sorted", "Plans": [under]}) == []
    join = {"Node Type": "Hash", "Plans": [under]}
    assert findings({**join, "Hash Batches": 4, "Original Hash Batches": 1}) == ["hashed on disk"]
    assert findings({**join, "Hash Batches": 1, "Original Hash Batches": 1}) == []


def test_3a_2_a_sort_or_hash_that_went_to_disk_in_a_parallel_worker_fails() -> None:
    """Under a Gather Merge each worker sorts its share: EXPLAIN ANALYZE reports the leader's
    sort on the node and each worker's in ``Workers`` (PostgreSQL 16, FORMAT JSON). A worker
    that wrote to disk is a sort on disk even when the leader's stayed in memory, or when the
    leader did not sort at all (review N5)."""
    under = scan("Index Scan", **{"Index Cond": f"({TENANT} AND {DATES})"})
    worker_disk = {"Worker Number": 0, "Sort Method": "external merge", "Sort Space Used": 9000,
                   "Sort Space Type": "Disk"}  # fmt: skip
    worker_mem = {"Worker Number": 1, "Sort Method": "quicksort", "Sort Space Used": 900,
                  "Sort Space Type": "Memory"}  # fmt: skip
    leader_mem = {"Node Type": "Sort", "Sort Method": "quicksort", "Sort Space Type": "Memory",
                  "Sort Space Used": 900, "Plans": [under]}  # fmt: skip
    gather = {"Node Type": "Gather Merge", "Plans": []}
    both = {**leader_mem, "Workers": [worker_mem, worker_disk]}
    assert findings({**gather, "Plans": [both]}) == ["sorted on disk"]
    no_leader = {"Node Type": "Sort", "Plans": [under], "Workers": [worker_disk]}
    assert findings({**gather, "Plans": [no_leader]}) == ["sorted on disk"]
    assert findings({**gather, "Plans": [{**leader_mem, "Workers": [worker_mem]}]}) == []
    hashed = {"Node Type": "Aggregate", "Strategy": "Hashed", "Plans": [under],
              "HashAgg Batches": 1, "Disk Usage": 0}  # fmt: skip
    spilled = {**hashed, "Workers": [{"Worker Number": 0, "HashAgg Batches": 4,
                                      "Disk Usage": 4096}]}  # fmt: skip
    assert findings(spilled) == ["hashed on disk"]
    calm = {**hashed, "Workers": [{"Worker Number": 0, "HashAgg Batches": 1, "Disk Usage": 0}]}
    assert findings(calm) == []


def test_other_tables_are_not_held_to_the_rule() -> None:
    plan = {"Node Type": "Seq Scan", "Relation Name": "recommendation"}
    assert findings(plan) == []


# --- timing and budget ----------------------------------------------------------------------------


def test_budget_follows_from_the_2_second_bar() -> None:
    # 2,000 ms - 3 waves x (150 ms round trip + 50 ms app) = 1,400 ms of database time.
    assert g.WAVES == 3
    assert g.DB_BUDGET_MS == 1_400
    assert g.WARM_BUDGET_MS == 700
    assert g.COLD_BUDGET_MS == 1_400
    assert workload.OVERVIEW_BAR_MS == 2_000


def test_timing_adds_planning_and_execution() -> None:
    explained = [{"Plan": {}, "Planning Time": 1.5, "Execution Time": 10.25}]
    assert g.timing_ms(explained) == pytest.approx(11.75)
    assert g.buffers({"Shared Hit Blocks": 7, "Shared Read Blocks": 3}) == 10


def result(
    ms: list[list[float]], requests: list[str] | None = None, tier: str = "t5"
) -> g.WorkspaceResult:
    names = requests or [n for n, _, _ in workload.OVERVIEW]
    statements = [
        g.StatementResult(names[i % len(names)], i, "SELECT 1", runs, 1, {"Plan": {}})
        for i, runs in enumerate(ms)
    ]
    return g.WorkspaceResult("t", tier, statements)


def ten(per_statement: float, runs: int = 3) -> list[list[float]]:
    return [[per_statement] * runs for _ in workload.OVERVIEW]


def test_3a_2_under_budget_passes_and_over_budget_fails() -> None:
    n = len(workload.OVERVIEW)
    assert g.verdict([result(ten(g.WARM_BUDGET_MS / n))]).ok  # exactly the budget
    over = g.verdict([result(ten(g.WARM_BUDGET_MS / n + 0.01))])
    assert not over.ok
    assert "Overview SQL" in over.problems[0]


def test_median_is_used_for_the_warm_run() -> None:
    n = len(workload.OVERVIEW)
    # One slow outlier per statement does not move the median.
    runs = [[g.WARM_BUDGET_MS, 1.0, 1.0] for _ in range(n)]
    assert g.verdict([result(runs)]).ok


def test_cold_run_has_its_own_budget() -> None:
    n = len(workload.OVERVIEW)
    first_slow = [[g.COLD_BUDGET_MS / n + 1, 1.0, 1.0] for _ in range(n)]
    assert g.verdict([result(first_slow)]).ok  # not judged as cold unless asked
    cold = g.verdict([result(first_slow)], cold=True)
    # Over the cold budget: reported, not failed (a runner's disk, ADR-028 §4.2).
    assert cold.ok and cold.problems == [] and "cold" in cold.timing[0]
    within = [[g.COLD_BUDGET_MS / n, 1.0, 1.0] for _ in range(n)]
    assert g.verdict([result(within)], cold=True).ok


def test_a_cold_run_is_judged_by_the_cold_budget_only() -> None:
    """The cold step explains each statement once, right after the restart: that one run is
    the cold time, not a warm median (CI run 51577949014 failed xl on both)."""
    n = len(workload.OVERVIEW)
    once = [[g.COLD_BUDGET_MS / n] for _ in range(n)]  # over the warm budget, within the cold
    assert g.verdict([result(once)], cold=True).ok


def test_3a_2_xl_cold_time_over_its_ceiling_is_reported_not_failed() -> None:
    """Founder decision 24 Dec 2026: the XL workspace's cold first Overview may take up to
    about 2.4 s. CI measured 1,019 to 4,700 ms of database time for the same SQL on different
    runners (4,700 then 3,324 ms on one runner's retry, run 51658275676), so cold time measures
    the runner's disk. Over 3,000 ms (XL) or the 1,400 ms cold budget (every other tier) it is
    reported in ``timing``, not failed; the staging run decides it (ADR-028 §4.2). XL keeps the
    700 ms warm budget and its plan rules, which still fail."""
    assert g.XL_COLD_ACCEPTED_MS == 2_400
    assert g.COLD_CEILING_MS == {"xl": 3_000.0}
    n = len(workload.OVERVIEW)
    measured = [[2404.2 / n] for _ in range(n)]
    v = g.verdict([result(measured, tier="xl")], cold=True)
    assert v.ok and v.problems == [] and v.timing == []
    assert len(v.notes) == 1 and "3000 ms" in v.notes[0] and "24 Dec 2026" in v.notes[0]
    at = g.verdict([result([[3000.0 / n] for _ in range(n)], tier="xl")], cold=True)
    assert at.ok and at.timing == []
    over = g.verdict([result([[3000.0 / n + 0.01] for _ in range(n)], tier="xl")], cold=True)
    assert over.ok and over.problems == [] and over.notes == []
    assert len(over.timing) == 1 and "xl: cold Overview SQL" in over.timing[0]
    assert "3000 ms" in over.timing[0]
    # Every other tier: over 1,400 ms cold is reported too.
    t5 = g.verdict([result(measured, tier="t5")], cold=True)
    assert t5.ok and len(t5.timing) == 1 and "1400 ms" in t5.timing[0]
    # Warm: 700 ms for XL too.
    assert not g.verdict([result(ten(g.WARM_BUDGET_MS / n + 0.01), tier="xl")]).ok
    # Its plan rules still fail it.
    shape = result(measured, tier="xl")
    shape.findings.append(g.Finding("daily", 3, "cost_daily", "Seq Scan", "reads the whole table"))
    assert not g.verdict([shape], cold=True).ok


def blocks_result(total: int, tier: str = "xl", ms: float = 1.0) -> g.WorkspaceResult:
    """One Overview, ``ms`` per statement, whose statements read ``total`` blocks in all."""
    r = result([[ms] for _ in workload.OVERVIEW], tier=tier)
    for s in r.statements:
        s.blocks = 0
    r.statements[0].blocks = total
    return r


def test_3a_2_xl_cold_blocks_ceiling_is_derived_from_the_measured_figure() -> None:
    """The ceiling is not a number typed in: it is CI's measured XL cold blocks with the fixed
    seed (3a-2c) times the headroom first set on 25 Dec 2026, 52,000 over 48,985 (about +6.2%),
    rounded up to the next 1,000 (controller's decision, ADR-028 §4.2). Re-baselining changes
    the measured figure and its evidence, in its own PR."""
    assert g.BLOCK_HEADROOM == (52_000, 48_985)
    assert g.ceiling_for(48_985) == 52_000
    assert g.ceiling_for(48_986) == 53_000
    assert g.ceiling_for(50_000) == 54_000  # 53,077 rounded up
    assert g.ceiling_for(1) == 1_000
    # On main with CUR (#195, f84f875): 49,364 cold in run 51709489055, so 52,402 -> 53,000.
    assert g.XL_COLD_BLOCKS_MEASURED == 49_364
    assert g.ceiling_for(49_364) == 53_000
    assert {"xl": g.ceiling_for(g.XL_COLD_BLOCKS_MEASURED)} == g.COLD_BLOCK_CEILING
    # The headroom stays under one more full XL month read (about 5,200 blocks).
    most = g.COLD_BLOCK_CEILING["xl"]
    assert most - g.XL_COLD_BLOCKS_MEASURED < 5_200
    # Above 58,000 measured the controller decides first (coordinator, 25 Dec 2026).
    assert g.XL_COLD_BLOCKS_MEASURED <= 58_000


def test_3a_2_xl_cold_blocks_are_held_to_a_ceiling() -> None:
    """Blocks read do not change with the runner the way time does: on 24 Dec 2026 the same SQL
    read 52,642 to 56,943 blocks cold in twelve CI runs while its time went from 1,019 to
    4,700 ms. The seed's four jobs writing cost_daily at once spread them by about 8%; with one
    writer (3a-2c) CI reads the same figure every run. A plan that reads more than the ceiling,
    or one more full XL month (about 5,200 blocks), fails on any runner, on the first run
    (ADR-028 §4.2)."""
    most = g.COLD_BLOCK_CEILING["xl"]
    assert g.verdict([blocks_result(most - 1)], cold=True).ok
    assert g.verdict([blocks_result(most)], cold=True).ok
    over = g.verdict([blocks_result(most + 1)], cold=True)
    assert not over.ok and over.timing == []
    assert over.problems == [
        f"xl: cold Overview read {most + 1} blocks > its {most} block ceiling (ADR-028 §4.2)"
    ]
    assert not g.verdict([blocks_result(g.XL_COLD_BLOCKS_MEASURED + 5_200)], cold=True).ok
    # Every statement's blocks count.
    split = blocks_result(most // 2 + 1)
    split.statements[1].blocks = most - most // 2
    assert not g.verdict([split], cold=True).ok
    # The other tiers have no block ceiling, and a warm run is judged on its time.
    assert g.verdict([blocks_result(100_000, tier="t5")], cold=True).ok
    assert g.verdict([blocks_result(100_000)]).ok


def test_3a_2_cold_time_is_advisory_and_everything_else_fails_ci() -> None:
    """Cold time on a GitHub-hosted runner measures that VM's disk: the same SQL took 1,019 to
    4,700 ms, and a retry on the same VM took 3,324 ms (run 51658275676). A cold run over its
    budget or ceiling exits 0 and is reported (``timing``, a warning annotation); a slower plan
    shows as a finding, more blocks or a slower warm run, which all fail on the first run, as
    does an empty capture (ADR-028 §4.2). There is no retry."""
    n = len(workload.OVERVIEW)
    assert not hasattr(g, "RETRY_EXIT")
    slow_xl = result([[3000.0 / n + 0.01] for _ in range(n)], tier="xl")
    v = g.verdict([slow_xl], cold=True)
    assert v.ok and v.problems == [] and len(v.timing) == 1
    assert g.exit_code(v) == 0
    slow_t5 = g.verdict([result([[g.COLD_BUDGET_MS / n + 0.01] for _ in range(n)])], cold=True)
    assert slow_t5.ok and len(slow_t5.timing) == 1 and g.exit_code(slow_t5) == 0
    fine = g.verdict([result([[1.0] for _ in range(n)], tier="xl")], cold=True)
    assert fine.ok and fine.timing == [] and g.exit_code(fine) == 0
    # Anything else fails, with the slow time still reported beside it.
    shape = result([[3000.0 / n + 0.01] for _ in range(n)], tier="xl")
    shape.findings.append(g.Finding("daily", 3, "cost_daily", "Seq Scan", "reads the whole table"))
    found = g.verdict([shape], cold=True)
    assert not found.ok and len(found.problems) == 1 and len(found.timing) == 1
    assert g.exit_code(found) == 1
    most = g.COLD_BLOCK_CEILING["xl"]
    heavy = g.verdict([blocks_result(most + 1, ms=3000.0 / n + 0.01)], cold=True)
    assert heavy.problems == [
        f"xl: cold Overview read {most + 1} blocks > its {most} block ceiling (ADR-028 §4.2)"
    ]
    assert len(heavy.timing) == 1 and g.exit_code(heavy) == 1
    empty = g.verdict([slow_xl, g.WorkspaceResult("t", "t5", [])], cold=True)
    assert g.exit_code(empty) == 1
    assert empty.problems == [f"t5: no SQL captured for {name}" for name in g.OVERVIEW_REQUESTS]
    # A warm run over its budget fails, and is not "timing".
    warm = g.verdict([result(ten(g.WARM_BUDGET_MS / n + 0.01))])
    assert not warm.ok and warm.timing == [] and g.exit_code(warm) == 1


def test_3a_2_cold_time_becomes_a_warning_annotation() -> None:
    """Each cold time over its budget or ceiling becomes one GitHub ``::warning::`` workflow
    command ("Creates a warning message and prints the message to the log", GitHub docs,
    workflow commands, read 24 Dec 2026), on one line with no ``::`` inside the message so the
    runner reads it as one command. Nothing else does."""
    n = len(workload.OVERVIEW)
    v = g.verdict([result([[4699.8 / n] for _ in range(n)], tier="xl")], cold=True)
    assert g.warning_commands(v) == [
        "::warning title=Performance gate (advisory)::"
        "xl: cold Overview SQL 4700 ms > its 3000 ms ceiling "
        "(founder decision 24 Dec 2026: up to about 2,400 ms). Cold time is advisory in CI "
        "(the runner's disk); the staging run decides it (ADR-028 §4.2)."
    ]
    for line in g.warning_commands(v):
        message = line.split("::", 2)[2]
        assert "::" not in message and "\n" not in line and "\r" not in line and "%" not in line
    fine = g.verdict([result([[1.0] for _ in range(n)], tier="xl")], cold=True)
    assert g.warning_commands(fine) == []
    warm = g.verdict([result(ten(g.WARM_BUDGET_MS / n + 0.01))])
    assert g.warning_commands(warm) == []


def test_3a_2_a_warning_message_is_escaped_as_the_actions_toolkit_does() -> None:
    """The runner reads a workflow command up to the end of its line, so a message must not
    carry a raw newline: the message is escaped as actions/toolkit's ``escapeData`` does
    (``%`` to ``%25``, carriage return to ``%0D``, line feed to ``%0A``, in that order, so an
    escape already in the text is not read back as a newline). The title is a fixed property
    with none of those and no ``:`` or ``,`` (``escapeProperty`` would escape those too)."""
    assert g.escape_data("a%0Ab\r\nc%") == "a%250Ab%0D%0Ac%25"
    v = g.Verdict(True, [], timing=["xl: 100% slower\nsecond line\r"])
    (line,) = g.warning_commands(v)
    assert "\n" not in line and "\r" not in line
    assert line.split("::", 2)[2].startswith("xl: 100%25 slower%0Asecond line%0D. Cold time")
    title = "Performance gate (advisory)"
    assert f"::warning title={title}::" in line
    assert not any(c in title for c in "%\r\n:,")


def test_3a_2_the_gate_pins_the_calendar_of_the_cost_requests() -> None:
    """``--today`` goes to every cost request of the Overview (the routes take ``today`` so
    tests and demos can pin the month), so a seed with the same ``--today`` gives the same
    windows and the same blocks every run; the other requests are left alone."""
    base, day = "/v1/tenants/t", date(2026, 12, 24)
    assert g.overview_url(base, "/costs/summary", "cost", day) == (
        "/v1/tenants/t/costs/summary?today=2026-12-24"
    )
    assert g.overview_url(base, "/costs/daily?days=30", "cost", day) == (
        "/v1/tenants/t/costs/daily?days=30&today=2026-12-24"
    )
    assert g.overview_url(base, "/fx/current", "api", day) == "/v1/tenants/t/fx/current"
    assert g.overview_url(base, "/v1/me", "api", day) == "/v1/me"
    assert g.overview_url(base, "/costs/summary", "cost", None) == "/v1/tenants/t/costs/summary"
    pinned = [g.overview_url(base, p, k, day) for _, p, k in workload.OVERVIEW]
    assert sum("today=2026-12-24" in u for u in pinned) == 5  # summary, credits, daily, ...


def test_3a_2_the_cli_reports_cold_time_and_exits_on_the_rest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """main: a cold run over its ceiling exits 0, says so in the summary and the report, and
    prints a warning annotation; the same run with a plan finding exits 1. ``--retry`` is gone.
    ``--today`` reaches the capture."""
    n = len(workload.OVERVIEW)
    tenant = "00000000-0000-0000-0000-000000000001"
    manifest = tmp_path / "seed.json"
    manifest.write_text(
        json.dumps([{"tier": "xl", "tenantId": tenant, "emails": ["a@example.com"]}]),
        encoding="utf-8",
    )
    sql = tmp_path / "sql.json"
    g.save_capture(sql, {"xl": []})
    monkeypatch.setattr(g, "_configure", lambda url: None)
    slow = [[3000.0 / n + 0.01] for _ in range(n)]
    monkeypatch.setattr(g, "check_workspace", lambda *a, **k: result(slow, tier="xl"))
    summary, report = tmp_path / "summary.md", tmp_path / "cold.json"
    args = ["--database-url", "postgresql://x", "--manifest", str(manifest), "--tiers", "xl",
            "--captured", str(sql), "--cold", "--runs", "1", "--summary", str(summary),
            "--report", str(report)]  # fmt: skip
    capsys.readouterr()
    assert g.main(args) == 0
    out = capsys.readouterr().out
    first = summary.read_text(encoding="utf-8")
    assert "passed, cold time over (advisory)" in first and "FAILED" not in first
    assert "Cold time over its budget or ceiling" in first and "xl: cold Overview SQL" in first
    assert "once more" not in first and "retry" not in first
    warning = [line for line in out.splitlines() if line.startswith("::warning ")]
    assert len(warning) == 1 and "xl: cold Overview SQL" in warning[0]
    saved = json.loads(report.read_text(encoding="utf-8"))
    assert saved["ok"] is True and saved["problems"] == [] and len(saved["coldTime"]) == 1
    assert "retry" not in saved
    with pytest.raises(SystemExit) as gone:
        g.main([*args, "--retry"])
    assert gone.value.code == 2

    def with_a_finding(*a: Any, **k: Any) -> g.WorkspaceResult:
        r = result(slow, tier="xl")
        r.findings.append(g.Finding("daily", 3, "cost_daily", "Seq Scan", "reads the whole table"))
        return r

    monkeypatch.setattr(g, "check_workspace", with_a_finding)
    capsys.readouterr()
    assert g.main(args) == 1
    failed = summary.read_text(encoding="utf-8")[len(first) :]
    assert "FAILED" in failed and "Seq Scan" in failed and "xl: cold Overview SQL" in failed
    assert sum(line.startswith("::warning ") for line in capsys.readouterr().out.splitlines()) == 1

    seen: list[Any] = []
    monkeypatch.setattr(
        g, "capture_workspace", lambda email, t, today=None: seen.append((t, today)) or []
    )
    out = tmp_path / "caps.json"
    base = ["--database-url", "postgresql://x", "--manifest", str(manifest), "--tiers", "xl"]
    assert g.main([*base, "--capture-only", str(out), "--today", "2026-12-24"]) == 0
    assert g.main([*base, "--capture-only", str(out)]) == 0
    assert seen == [(tenant, date(2026, 12, 24)), (tenant, None)]


def run_cold_step(tmp_path: Path, codes: list[int]) -> tuple[int, list[str]]:
    """Run ci.yml's cold step in bash with docker, sudo and uv stubbed: each gate run exits
    with the next of ``codes``. Returns the step's exit code and what the stubs were asked."""
    flow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    step = next(
        s for s in flow["jobs"]["perf-gate"]["steps"] if s.get("name", "").startswith("Gate, cold")
    )
    stubs = tmp_path / "bin"
    stubs.mkdir(parents=True)
    log = tmp_path / "calls.log"
    (tmp_path / "codes").write_text("\n".join(map(str, codes)) + "\n", encoding="utf-8")
    stub = '#!/bin/sh\necho "$(basename "$0") $*" >> "$LOG"\n'
    for name in ("docker", "sync"):
        (stubs / name).write_text(stub, encoding="utf-8", newline="\n")
    # sudo tee reads what is piped to it.
    (stubs / "sudo").write_text(stub + "cat > /dev/null\n", encoding="utf-8", newline="\n")
    (stubs / "uv").write_text(
        '#!/bin/sh\necho "uv $*" >> "$LOG"\ncode=$(head -n 1 "$CODES")\n'
        'sed -i 1d "$CODES"\nexit "$code"\n',
        encoding="utf-8",
        newline="\n",
    )
    for f in stubs.iterdir():
        f.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "LOG": str(log),
        "CODES": str(tmp_path / "codes"),
        "PG": "pg",
        "APP_URL": "postgresql://x",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
    }
    bash = shutil.which("bash")
    assert bash, "bash runs the workflow's steps"
    done = subprocess.run(  # noqa: S603 - the workflow's own step, stubbed
        [bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return done.returncode, calls


def test_3a_2_ci_runs_the_cold_gate_once(tmp_path: Path) -> None:
    """ci.yml's cold step restarts PostgreSQL, drops the runner's page cache and runs the cold
    gate once; its exit code is the step's. No code is special any more: cold time is advisory
    inside the gate, so a retry has nothing left to decide (ADR-028 §4.2)."""
    code, calls = run_cold_step(tmp_path / "a", [0])
    gates = [c for c in calls if c.startswith("uv ")]
    assert code == 0 and len(gates) == 1 and "--cold" in gates[0] and "--retry" not in gates[0]
    assert "--report perf-gate-cold.json" in gates[0]
    restart = calls.index(next(c for c in calls if c.startswith("docker restart")))
    drop = calls.index(next(c for c in calls if c.startswith("sudo tee /proc/sys/vm/drop_caches")))
    assert restart < drop < calls.index(gates[0])
    for i, gate_code in enumerate((1, 4)):
        code, calls = run_cold_step(tmp_path / f"f{i}", [gate_code, 0])
        assert code == gate_code and sum(c.startswith("uv ") for c in calls) == 1
        assert sum(c.startswith("docker restart") for c in calls) == 1


def test_3a_2_ci_pins_the_perf_gates_calendar() -> None:
    """The seed and the captured Overview use one fixed day: 24 Dec 2026, the day decision (a)'s
    times and the block ceiling were measured (ADR-028 §4.2). Both reports are kept."""
    flow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    job = flow["jobs"]["perf-gate"]
    assert job["env"]["PERF_TODAY"] == "2026-12-24"
    # One command per line, continuation lines joined.
    runs = {
        s.get("name", ""): s.get("run", "").replace("\\\n", " ").splitlines() for s in job["steps"]
    }
    seed = next(r for n, r in runs.items() if n.startswith("Seed 13 months"))
    command = next(line for line in seed if "cloudoptics.perf.seed" in line)
    assert '--today "$PERF_TODAY"' in command
    capture = [line for line in runs["Gate, warm (median of 3 runs)"] if "--capture-only" in line]
    assert len(capture) == 1 and '--today "$PERF_TODAY"' in capture[0]
    upload = next(s for s in job["steps"] if "upload-artifact" in s.get("uses", ""))
    assert upload["with"]["path"].split() == [
        "perf-seed.json",
        "perf-gate-warm.json",
        "perf-gate-cold.json",
    ]


def test_3a_2c_ci_seeds_with_autovacuum_off_for_cost_daily() -> None:
    """Autovacuum leaves cost_daily alone from before the seed until VACUUM ANALYZE has run, and
    gets its default back after: a vacuum part-way through the seed records free space that
    the writer may then fill, at a moment that differs from run to run (3a-2c)."""
    flow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = flow["jobs"]["perf-gate"]["steps"]
    seed = next(s for s in steps if s.get("name", "").startswith("Seed 13 months"))
    lines = seed["run"].replace("\\\n", " ").splitlines()

    def at(text: str) -> int:
        [i] = [k for k, line in enumerate(lines) if text in line]
        return i

    off = at('ALTER TABLE cost_daily SET (autovacuum_enabled = false)"')
    assert off < at("cloudoptics.perf.seed") < at('-c "VACUUM ANALYZE"')
    assert at('-c "VACUUM ANALYZE"') < at('ALTER TABLE cost_daily RESET (autovacuum_enabled)"')
    assert all(line.strip().startswith(("docker exec", "uv run")) for line in lines if line)


def test_the_cold_summary_shows_the_first_run_not_the_median() -> None:
    r = result([[30.0, 5.0, 5.0], [80.0, 50.0, 50.0]], requests=["me", "summary"])
    cold = g.summary_markdown([r], g.Verdict(True, []), cold=True)
    assert "Cold (first run)" in cold and "| 110.0 |" in cold and "summary (80.0 ms)" in cold
    warm = g.summary_markdown([r], g.Verdict(True, []), cold=False)
    assert "Warm (median)" in warm and "| 55.0 |" in warm and "summary (50.0 ms)" in warm


def test_3a_2_the_cold_summary_shows_the_xl_blocks_drift_from_the_measured_figure() -> None:
    """The #217 review: every PR's cold summary shows what its SQL costs in blocks against the
    figure the ceiling is derived from (#200 adds about +52). A move of more than 1,000 either
    way calls for re-baselining, in its own PR (ADR-028 §4.2): upwards the headroom would
    shrink to under 2,700 blocks, and a fall of about 1,600 would let one more full XL month
    (about 5,200 blocks) pass under the ceiling. Within the rule, that month still fails."""
    m = g.XL_COLD_BLOCKS_MEASURED
    assert g.REBASELINE_BLOCKS == 1_000
    assert m - g.REBASELINE_BLOCKS + 5_200 > g.COLD_BLOCK_CEILING["xl"]

    def cold(*results: g.WorkspaceResult) -> str:
        return g.summary_markdown(list(results), g.Verdict(True, []), cold=True)

    assert f"| {m + 52} (+52 on {m}) |" in cold(blocks_result(m + 52))
    assert f"| {m} (+0 on {m}) |" in cold(blocks_result(m))
    assert f"| {m + 1_000} (+1000 on {m}) |" in cold(blocks_result(m + 1_000))
    assert f"| {m + 1_001} (+1001 on {m}: re-baseline) |" in cold(blocks_result(m + 1_001))
    assert f"| {m - 1_001} (-1001 on {m}: re-baseline) |" in cold(blocks_result(m - 1_001))
    text = cold(blocks_result(m + 52), blocks_result(100_000, tier="t5"))
    assert "| 100000 |" in text  # no measured figure for t5
    assert (
        f"XL blocks against XL_COLD_BLOCKS_MEASURED ({m}): a move of more than 1000 either way "
        "calls for re-baselining (3 CI runs, in its own PR; ADR-028 §4.2)." in text
    )
    # A warm run reads a different figure (no catalog reads after a restart): no drift there.
    warm = g.summary_markdown([blocks_result(m)], g.Verdict(True, []), cold=False)
    assert f"on {m}" not in warm and "XL_COLD_BLOCKS_MEASURED" not in warm


def test_a_request_without_sql_fails_so_an_empty_capture_cannot_pass() -> None:
    v = g.verdict([g.WorkspaceResult("t", "xl", [])])
    assert not v.ok
    assert any("no SQL captured for summary" in p for p in v.problems)


def test_findings_fail_the_verdict() -> None:
    r = result(ten(1.0))
    r.findings.append(g.Finding("daily", 3, "cost_daily", "Seq Scan", "reads the whole table"))
    v = g.verdict([r])
    assert not v.ok and "daily statement 3" in v.problems[0]


def test_summary_names_the_slowest_request() -> None:
    r = result([[5.0], [50.0]], requests=["me", "summary"])
    text = g.summary_markdown([r], g.Verdict(True, []), cold=False)
    assert "passed" in text and "summary (50.0 ms)" in text


def test_saved_statements_keep_their_parameter_types(tmp_path: Any) -> None:
    import uuid
    from datetime import date, datetime
    from decimal import Decimal

    params = {
        "t": uuid.UUID("00000000-0000-0000-0000-000000000001"),
        "d": date(2026, 12, 1),
        "at": datetime(2026, 12, 24, 8, 30),
        "x": Decimal("1.50"),
        "ids": [1, 2],
        "n": None,
        "flag": True,
        # The sign-in statement every request sends carries the keyed hash of the subject
        # (0079, ``app_user_sign_in``): bytea, which must come back as bytes.
        "h": bytes.fromhex("00ff10"),
    }
    caps = {"xl": [g.Captured("summary", "SELECT 1", params, {"t": "a", "u": "b"})]}
    g.save_capture(tmp_path / "c.json", caps)
    assert g.load_capture(tmp_path / "c.json") == caps
    with pytest.raises(TypeError):
        g.save_capture(tmp_path / "bad.json", {"xl": [g.Captured("me", "x", {"o": object()}, {})]})


def test_3a_2_the_replay_runs_with_the_apps_jit_setting() -> None:
    """The app's connections run without JIT (``db_jit`` off): the gate explains each statement
    the same way, or CI would time compiling that production never does (ADR-028 §6.3)."""
    assert g.replay_settings(jit=False, no_seqscan=False) == ["SET LOCAL jit = off"]
    assert g.replay_settings(jit=True, no_seqscan=False) == []
    assert g.replay_settings(jit=False, no_seqscan=True) == [
        "SET LOCAL jit = off",
        "SET LOCAL enable_seqscan = off",
    ]


def test_statements_are_rewritten_with_numbered_parameters_for_prepare() -> None:
    """PREPARE takes $1, $2, ...: each named parameter gets one number however often it is
    used, ``%%`` is a literal percent sign, and positional ``%s`` count in order."""
    text, values = g.to_positional(
        "SELECT a FROM t WHERE x = %(x)s AND y LIKE 'a%%' AND (z = %(x)s OR w = %(w)s)",
        {"x": 1, "w": "b", "unused": 3},
    )
    assert text == "SELECT a FROM t WHERE x = $1 AND y LIKE 'a%' AND (z = $1 OR w = $2)"
    assert values == [1, "b"]
    assert g.to_positional("SELECT %s, %s", (5, 6)) == ("SELECT $1, $2", [5, 6])
    assert g.to_positional("SELECT 1", None) == ("SELECT 1", [])


def test_3a_2_the_generic_replay_forces_a_generic_plan() -> None:
    """psycopg prepares a statement after 5 executions on a connection (prepare_threshold), and
    PostgreSQL may then run it with a generic plan, made without the parameters' values
    (PREPARE docs). The gate replays each statement once that way (review N5)."""
    assert g.replay_settings(jit=False, no_seqscan=True, generic=True) == [
        "SET LOCAL jit = off",
        "SET LOCAL enable_seqscan = off",
        "SET LOCAL plan_cache_mode = force_generic_plan",
    ]
    assert g.GENERIC not in g.replay_settings(jit=False, no_seqscan=True)


def test_3a_2_a_finding_in_a_generic_plan_fails_the_gate() -> None:
    """The plan rules read the generic replay's plans too, and say which plan broke them."""
    good = {"Plan": agg(scan("Index Scan", **{"Index Cond": f"({TENANT} AND {DATES})"}))}
    whole = {"Plan": agg(scan("Seq Scan", Filter=f"({TENANT} AND {DATES})"))}
    custom = [g.StatementResult("daily", 3, "SELECT 1", [1.0], 1, good)]
    generic = [g.StatementResult("daily", 3, "SELECT 1", [1.0], 1, whole)]
    assert g.plan_findings(custom, [], INDEX_TABLES) == []
    found = g.plan_findings(custom, generic, INDEX_TABLES)
    assert [f.problem for f in found] == ["reads the whole table (generic plan)"]
    assert [f.problem for f in g.plan_findings(generic, [], INDEX_TABLES)] == [
        "reads the whole table"
    ]
    r = result(ten(1.0))
    r.findings += found
    v = g.verdict([r])
    assert not v.ok and "generic plan" in v.problems[0]


def test_3a_2_an_unexpected_error_prints_its_type_only(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """CI logs are public: a psycopg error carries the SQL and its parameters (review N7)."""

    def boom(argv: Any = None) -> int:
        raise RuntimeError("SELECT * FROM cost_daily WHERE tenant_id = 'secret-tenant'")

    monkeypatch.setattr(g, "main", boom)
    assert g.cli([]) == 1
    out = capsys.readouterr()
    assert "RuntimeError" in out.err and "secret-tenant" not in out.err + out.out

    # The gate's own messages are shown.
    def own(argv: Any = None) -> int:
        raise g.GateError("me answered 500")

    monkeypatch.setattr(g, "main", own)
    assert g.cli([]) == 1
    assert "me answered 500" in capsys.readouterr().err


# --- against the database: the real routes, the real SQL ---------------------------------------


async def test_3a_2_app_connections_run_without_jit(app: Any) -> None:
    """JIT compiling costs more than it saves on the Overview's statements: 30 ms for a lookup
    of three blocks, 200 ms of a 270 ms statement, on the CI runner (ADR-028 §6.3; PostgreSQL
    docs, "When to JIT?"). Both of the app's pools connect with it off unless the setting
    turns it back on."""
    from sqlalchemy import text

    from cloudoptics.platform.db import get_sessionmaker, get_side_engine
    from cloudoptics.platform.settings import get_settings

    assert get_settings().db_jit is False
    async with get_sessionmaker()() as session:
        assert (await session.execute(text("SHOW jit"))).scalar() == "off"
    async with get_side_engine().connect() as conn:
        assert (await conn.execute(text("SHOW jit"))).scalar() == "off"


def test_3a_2_the_jit_startup_parameter_needs_a_direct_database_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The app turns JIT off with libpq's ``options`` startup parameter. PgBouncer (behind
    DigitalOcean's connection pools) "allows only parameters it can keep track of in startup
    packets... All other parameters will raise an error" (pgbouncer.org, config), and jit is
    not one of them. So staging's database URLs must stay the cluster's own connection, never a
    pool's, until JIT is turned off another way first (ADR-028 §6.3 and §7.2): this test fails
    when provision.py builds the app's URL from anything but the cluster's connection."""
    import importlib.util
    from pathlib import Path

    from cloudoptics.platform import db
    from cloudoptics.platform.settings import get_settings

    assert get_settings().db_jit is False
    assert db._connect_args()["options"] == "-c jit=off"  # beside connect_timeout (ADR-029)
    path = Path(__file__).resolve().parents[3] / "infra" / "digitalocean" / "provision.py"
    spec = importlib.util.spec_from_file_location("provision_jit", path)
    assert spec and spec.loader
    provision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(provision)
    paths: list[str] = []

    def call(method: str, url: str, body: Any = None) -> dict[str, Any]:
        paths.append(url)
        users = [{"name": n, "password": f"pw-{n}"} for n in ("doadmin", "cloudoptics_app")]
        return {"users": users}

    monkeypatch.setattr(provision, "call", call)
    cluster = {"id": "c1", "connection": {"host": "db-direct.example.com", "port": 25060}}
    urls = provision.app_secrets(cluster)
    for key in ("APP_DATABASE_URL", "OWNER_DATABASE_URL"):
        assert "@db-direct.example.com:25060/" in urls[key], key
    assert not any("/pools" in u for u in paths)


@pytest.fixture
def gate_settings(app: Any) -> Any:
    """The gate's settings (query cache off), put back afterwards for the other tests."""
    import os

    from cloudoptics.platform.settings import get_settings

    before = os.environ.get("CLOUDOPTICS_QUERY_CACHE_ENTRIES")
    os.environ["CLOUDOPTICS_QUERY_CACHE_ENTRIES"] = "0"
    get_settings.cache_clear()
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("CLOUDOPTICS_QUERY_CACHE_ENTRIES", None)
        else:
            os.environ["CLOUDOPTICS_QUERY_CACHE_ENTRIES"] = before
        get_settings.cache_clear()


def test_3a_2_the_gate_reads_the_overviews_own_sql_and_its_indexes(
    database: dict[str, str], gate_settings: Any
) -> None:
    """Seeds a workspace, loads its Overview through the app, and explains every statement:
    every request ran SQL, cost_daily is read by the workspace's index with the dates in the
    Index Cond, and nothing is left behind by the rolled-back EXPLAIN ANALYZE. The seed and the
    capture share a pinned day that is not today, and every cost request reads that calendar."""
    import psycopg

    from cloudoptics.perf import seed as s

    pinned = date(2026, 6, 30)
    tier = next(t for t in workload.tiers() if t.name == "t2")
    w = s.Workspace(201, 910, tier, True)
    url = database["app"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, autocommit=True) as conn:
        s.seed(conn, [w], pinned)
    captured = g.capture_workspace(w.users[0], str(w.tenant_id), pinned)
    assert {c.request for c in captured} >= set(g.OVERVIEW_REQUESTS)
    costs = [c for c in captured if "cost_daily" in c.sql]
    assert costs, "the Overview reads cost_daily"
    sent = {
        v
        for c in costs
        if isinstance(c.params, dict)
        for v in c.params.values()
        if type(v) is date and v.year < 9999
    }
    # The pinned day, its month and the next month's first day (an exclusive end), never today's.
    assert {pinned, date(2026, 6, 1), date(2026, 7, 1)} <= sent
    assert max(sent) == date(2026, 7, 1)
    assert {c.request for c in costs} >= {"summary", "credits", "daily", "breakdown", "changes"}
    # Read under the workspace's own row-level-security scope, as the app ran them.
    assert all(c.scope.get("t") == str(w.tenant_id) for c in costs)
    # Sign-in runs before a request sets the workspace: no scope is carried over.
    assert all(c.scope.get("t", "") == "" for c in captured if "app_user_sign_in" in c.sql)
    result = g.check_workspace(
        database["app"], str(w.tenant_id), "t2", captured, 2, no_seqscan=True, generic=True
    )
    assert len(result.statements) == len(captured)
    assert result.findings == []
    # Each statement once more as a generic plan: its parameters stay $n in the plan.
    assert len(result.generic) == len(captured)
    with_params = [x for x in result.generic if "%(" in x.sql and "cost_daily" in x.sql]
    assert with_params, "the Overview's statements take parameters"
    assert all(re.search(r"\$\d", json.dumps(x.plan)) for x in with_params)
    assert all(len(x.runs_ms) == 1 for x in result.generic)
    v = g.verdict([result])
    assert v.ok, v.problems
    with psycopg.connect(url, autocommit=True) as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute(s.SCOPE, {"t": str(w.tenant_id)})
        cur.execute("SELECT count(*) FROM ingest_batch")
        assert cur.fetchone() == (13,)


# --- a warm time-only failure is re-measured once; the runner's speed is reported -------------


def warm(tier: str = "xl", per_statement: float | None = None) -> g.WorkspaceResult:
    """A warm Overview, every statement at ``per_statement`` ms (default: 1 ms)."""
    return result(ten(1.0 if per_statement is None else per_statement), tier=tier)


def over_budget(tier: str = "xl", ms: float = 718.0) -> g.WorkspaceResult:
    return warm(tier, ms / len(workload.OVERVIEW))


def test_3a_2_only_a_warm_failure_on_time_alone_is_re_measured() -> None:
    """PR #219 ran the same code twice (run 51709374517): XL warm 718.0 ms on the first
    attempt and 378.6 ms on the second, every figure about 1.9 times slower on the first, while
    blocks held (53,860 against 53,152): the runner was slow, the queries were the same. So a
    warm Overview over 700 ms with nothing else wrong is measured once more; plans, spills,
    an empty capture and the cold block ceiling stay hard and are never re-measured (ADR-028
    §4.2; Software Engineering at Google, ch. 11: rerunning limits a flaky test's cost but
    "is only delaying the need to address the root cause")."""
    slow = g.verdict([over_budget()])
    assert not slow.ok and g.time_only(slow)
    assert g.time_only(g.verdict([over_budget("xl"), over_budget("t5")]))
    assert not g.time_only(g.verdict([warm()]))  # nothing to re-measure
    found = over_budget()
    found.findings.append(g.Finding("daily", 3, "cost_daily", "Seq Scan", "reads the whole table"))
    assert not g.time_only(g.verdict([found]))
    assert not g.time_only(g.verdict([over_budget(), g.WorkspaceResult("t", "t5", [])]))
    most = g.COLD_BLOCK_CEILING["xl"]
    assert not g.time_only(g.verdict([blocks_result(most + 1)], cold=True))
    # A cold run's time never fails, so there is nothing of it to re-measure either.
    assert not g.time_only(g.verdict([blocks_result(1, ms=3000.0)], cold=True))


def test_3a_2_a_re_measured_warm_overview_fails_only_when_both_are_over() -> None:
    slow = g.verdict([over_budget()])
    passed = g.remeasured(slow, g.verdict([warm("xl", 378.6 / len(workload.OVERVIEW))]))
    assert passed.ok and passed.problems == [] and g.exit_code(passed) == 0
    assert passed.remeasure == [
        "xl: 718 ms, then 379 ms on the re-measure: time-only failure re-measured; the runner "
        "was slow (budget 700 ms)"
    ]
    both = g.remeasured(slow, g.verdict([over_budget(ms=734.8)]))
    assert not both.ok and g.exit_code(both) == 1
    assert both.problems == ["xl: Overview SQL 718 ms, then 735 ms re-measured > 700 ms"]
    assert both.remeasure == [
        "xl: 718 ms, then 735 ms on the re-measure: over the budget both times (budget 700 ms)"
    ]
    # Plans stay hard: a finding on the re-measure fails even when its time is fine.
    found = warm()
    found.findings.append(g.Finding("daily", 3, "cost_daily", "Seq Scan", "reads the whole table"))
    hard = g.remeasured(slow, g.verdict([found]))
    assert not hard.ok and hard.problems == [
        "xl: daily statement 3: cost_daily Seq Scan: reads the whole table"
    ]


def test_3a_2_a_tier_that_slows_on_the_re_measure_fails() -> None:
    """The #217 review's case: XL 718 ms, then 380 ms, while t5 went from 160 ms to 720 ms. The
    runner recovered and t5 got slower: the opposite of runner noise, so t5 fails, and the
    summary says why."""
    first = g.verdict([over_budget("xl"), over_budget("t5", 160.0)])
    assert g.time_only(first) and first.slow == ["xl"]
    second = g.verdict([over_budget("xl", 380.0), over_budget("t5", 720.0)])
    v = g.remeasured(first, second)
    assert not v.ok and g.exit_code(v) == 1
    assert v.problems == ["t5: Overview SQL 160 ms, then 720 ms re-measured > 700 ms"]
    assert v.slow == ["t5"]
    assert v.remeasure == [
        "xl: 718 ms, then 380 ms on the re-measure: time-only failure re-measured; the runner "
        "was slow (budget 700 ms)",
        "t5: 160 ms, then 720 ms on the re-measure: within the budget first, over it once the "
        "runner had recovered, so not runner noise (budget 700 ms)",
    ]
    text = g.summary_markdown([over_budget("xl", 380.0), over_budget("t5", 720.0)], v, False)
    assert "## Performance gate (Overview, 13 months): FAILED" in text
    assert "- t5: Overview SQL 160 ms, then 720 ms re-measured > 700 ms" in text
    assert "so not runner noise" in text
    # Both over again fails both, in the order they were measured.
    both = g.remeasured(first, g.verdict([over_budget("xl", 735.0), over_budget("t5", 720.0)]))
    assert both.slow == ["xl", "t5"] and len(both.problems) == 2


def test_3a_2_main_re_measures_a_time_only_warm_failure_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """main: a warm time-only failure is measured again in the same job, on the same database,
    with fresh runs; the summary and the report show both measurements and the runner's
    calibration before each. A plan finding, or a cold run, is measured once."""
    tenant = "00000000-0000-0000-0000-000000000001"
    manifest = tmp_path / "seed.json"
    manifest.write_text(
        json.dumps([{"tier": "xl", "tenantId": tenant, "emails": ["a@example.com"]}]),
        encoding="utf-8",
    )
    sql = tmp_path / "sql.json"
    g.save_capture(sql, {"xl": []})
    monkeypatch.setattr(g, "_configure", lambda url: None)
    measured: list[g.WorkspaceResult] = []
    calibrated: list[float] = []

    def run(answers: list[g.WorkspaceResult], cal: list[float], *extra: str) -> tuple[int, str]:
        it, cals = iter(answers), iter(cal)
        monkeypatch.setattr(
            g, "check_workspace", lambda *a, **k: measured.append(r := next(it)) or r
        )
        monkeypatch.setattr(
            g, "calibration_ms", lambda url: calibrated.append(c := next(cals)) or c
        )
        summary, report = tmp_path / "summary.md", tmp_path / "report.json"
        summary.unlink(missing_ok=True)
        args = ["--database-url", "postgresql://x", "--manifest", str(manifest), "--tiers", "xl",
                "--captured", str(sql), "--summary", str(summary), "--report", str(report),
                *extra]  # fmt: skip
        code = g.main(args)
        return code, summary.read_text(encoding="utf-8")

    code, text = run([over_budget(), warm("xl", 378.6 / len(workload.OVERVIEW))], [61.0, 32.0])
    assert code == 0 and len(measured) == 2 and calibrated == [61.0, 32.0]
    assert "passed (time-only failure re-measured; the runner was slow)" in text
    assert "First measurement" in text and "Re-measured" in text
    n = len(workload.OVERVIEW)
    assert f"| xl | {n} | 718.0 |" in text and f"| xl | {n} | 378.6 |" in text
    assert text.index("First measurement") < text.index("718.0") < text.index("Re-measured")
    assert "61.0 ms before the first measurement, 32.0 ms before the re-measure" in text
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["ok"] is True and report["calibrationMs"] == [61.0, 32.0]
    assert report["firstMeasurement"]["problems"] == ["xl: Overview SQL 718 ms > 700 ms"]
    assert len(report["remeasured"]) == 1

    measured.clear(), calibrated.clear()
    code, text = run([over_budget(), over_budget(ms=734.8)], [61.0, 62.0])
    assert code == 1 and len(measured) == 2 and "FAILED" in text
    assert "over the budget both times" in text

    # A plan finding is never re-measured.
    measured.clear(), calibrated.clear()
    found = over_budget()
    found.findings.append(g.Finding("daily", 3, "cost_daily", "Seq Scan", "reads the whole table"))
    code, text = run([found], [61.0])
    assert code == 1 and len(measured) == 1 and "re-measure" not in text

    # Within budget: one measurement, one calibration line.
    measured.clear(), calibrated.clear()
    code, text = run([warm()], [40.0])
    assert code == 0 and len(measured) == 1
    assert "Runner calibration" in text and "40.0 ms" in text and "re-measure" not in text

    # Cold: the block ceiling is hard, there is no re-measure and no calibration (it would warm
    # the catalog before the cold read).
    measured.clear(), calibrated.clear()
    most = g.COLD_BLOCK_CEILING["xl"]
    code, text = run([blocks_result(most + 1)], [], "--cold", "--runs", "1")
    assert code == 1 and len(measured) == 1 and calibrated == []
    assert "Runner calibration" not in text


def test_3a_2_the_calibration_is_cpu_only_and_never_scales_the_budget() -> None:
    """A fixed statement that reads no table, timed as the gate times the Overview (planning
    plus execution, JIT as the app has it), median of 5: it shows a slow runner in the summary.
    The budget stays 700 ms whatever it says."""
    assert g.CALIBRATION_RUNS == 5
    assert "generate_series(1, 1000000)" in g.CALIBRATE and "FROM cost" not in g.CALIBRATE
    assert g.CALIBRATE.startswith("EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) SELECT")
    # The set-returning function stays in the SELECT list (ProjectSet streams it; in FROM it
    # would be gathered into a tuplestore, which spills to disk past work_mem).
    assert "FROM (SELECT generate_series" in g.CALIBRATE
    assert g.WARM_BUDGET_MS == 700
    text = g.summary_markdown([warm()], g.verdict([warm()]), False, calibration=[250.0])
    assert "Runner calibration" in text and "250.0 ms" in text
    assert "not used to scale the budget" in text and "Budget: 700 ms warm" in text


def test_3a_2_the_calibration_runs_on_the_database_and_reads_no_table(
    database: dict[str, str], gate_settings: Any
) -> None:
    import psycopg

    url = database["app"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, prepare_threshold=None) as conn:
        runs = g.calibration_runs(conn, settings=g.replay_settings(jit=False, no_seqscan=False))
        plan = conn.execute(g.CALIBRATE).fetchone()[0]  # type: ignore[index]
    assert len(runs) == g.CALIBRATION_RUNS and all(ms > 0 for ms in runs)
    assert "Relation Name" not in json.dumps(plan)
    assert g.calibration_ms(database["app"]) > 0


def test_3a_2_the_calibration_is_the_median_of_its_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """One slow or fast run does not move the reported figure."""
    import psycopg

    class Conn:
        def __enter__(self) -> Conn:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    seen: dict[str, Any] = {}

    def runs(conn: Any, *, settings: list[str]) -> list[float]:
        seen["settings"] = settings
        return [50.0, 1.0, 30.0, 900.0, 40.0]

    monkeypatch.setattr(psycopg, "connect", lambda url, **kw: seen.update(url=url) or Conn())
    monkeypatch.setattr(g, "calibration_runs", runs)
    assert g.calibration_ms("postgresql+psycopg://x/perf") == 40.0
    assert seen["url"] == "postgresql://x/perf"
    assert g.NO_JIT in seen["settings"] and g.NO_SEQSCAN not in seen["settings"]
