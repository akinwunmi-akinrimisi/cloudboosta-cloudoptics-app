"""The workload model (ADR-028 §2): every derived number follows from the quoted ones."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cloudoptics.perf import workload as w

ROOT = Path(__file__).resolve().parents[3]


def test_3a_2_ends_of_the_spend_range_match_the_assumptions() -> None:
    # A6: about 30 lines a day at $500 (1 account), 80 per account at $50,000 (20 accounts).
    assert w.lines_per_day(w.SPEND_MIN_USD) == w.LINES_AT_MIN
    assert w.lines_per_day(w.SPEND_MAX_USD) == w.MAX_ACCOUNTS * w.LINES_PER_ACCOUNT_AT_MAX
    assert w.accounts_for(w.SPEND_MIN_USD) == 1
    assert w.accounts_for(w.SPEND_MAX_USD) == w.MAX_ACCOUNTS


def test_tiers_cover_the_range_in_equal_log_steps() -> None:
    tiers = w.tiers()
    assert [t.name for t in tiers] == ["t1", "t2", "t3", "t4", "t5"]
    spends = [t.spend_usd_month for t in tiers]
    assert spends == sorted(spends)
    assert spends[0] > w.SPEND_MIN_USD
    assert spends[-1] < w.SPEND_MAX_USD
    assert spends[2] == 5_000  # the middle of $500-$50,000 on a log scale
    # Lines and accounts never fall as spend rises.
    assert [t.lines_per_day for t in tiers] == sorted(t.lines_per_day for t in tiers)
    assert [t.accounts for t in tiers] == sorted(t.accounts for t in tiers)


def test_expected_volume_is_the_paying_target_plus_the_free_workspaces() -> None:
    # ln(2500/500) / ln(100) = 34.9% of workspaces are on the Free plan (A1).
    assert w.paying_share() == pytest.approx(0.6505, abs=1e-4)
    assert w.expected_workspaces() == 80
    assert w.expected_workspaces() * w.paying_share() >= w.PAYING_WORKSPACES


def test_3a_2_three_times_expected_volume() -> None:
    e, x3 = w.volume(1), w.volume(3)
    assert x3.workspaces == 3 * e.workspaces == 240
    assert x3.users == 3 * e.users
    assert x3.cost_rows_13_months == 3 * e.cost_rows_13_months
    assert x3.peak_minute_page_views == pytest.approx(3 * e.peak_minute_page_views)
    # 80 workspaces x 4 users x 25% x 2.5 pages = 200 page views in the busiest hour.
    assert e.peak_hour_page_views == pytest.approx(200)
    assert e.peak_minute_page_views == pytest.approx(10)


def test_the_xl_workspace_has_three_times_the_largest_customers_lines() -> None:
    xl = w.xl_tier()
    assert xl.lines_per_day == 3 * w.lines_per_day(w.SPEND_MAX_USD)
    assert xl.lines_per_day > max(t.lines_per_day for t in w.tiers())


def test_page_mix_adds_up_and_the_overview_has_three_waves() -> None:
    assert sum(w.PAGE_MIX.values()) == pytest.approx(1.0)
    assert set(w.PAGE_MIX) == set(w.PAGES)
    assert len(w.PAGES["overview"]) == 3
    assert w.OVERVIEW[0][0] == "me"
    assert w.requests_per_page_view() == pytest.approx(5.7)


def test_3a_2_k6_reads_the_committed_model() -> None:
    """apps/e2e/load/workload.json is generated from this module; regenerate it with
    `uv run python -m cloudoptics.perf.workload --write` after a change."""
    committed = json.loads((ROOT / "apps/e2e/load/workload.json").read_text(encoding="utf-8"))
    assert committed == json.loads(json.dumps(w.k6_workload()))


def test_k6_rates_never_fall_below_the_model() -> None:
    rates = w.k6_workload()["rates"]
    assert rates["load3xPeakMinute"] >= w.volume(3).peak_minute_page_views
    assert rates["expectedPeakMinute"] >= w.volume(1).peak_minute_page_views
    assert rates["expectedPeakHour"] * 60 >= w.volume(1).peak_hour_page_views


def test_3a_2_k6_checks_the_bar_less_a_lagos_users_extra_round_trips() -> None:
    """k6 runs on a GitHub-hosted runner (the runner's log: Azure, eastus2), about 70 ms from
    London, not 150 ms as from Lagos (A9). Over the Overview's three waves a Lagos user waits
    about 240 ms more, so k6 checks the Overview against 1,750 ms, not 2,000 (review N2)."""
    waves = len(w.PAGES["overview"])
    assert w.runner_bar_ms() == 1_750
    assert w.runner_bar_ms() <= w.OVERVIEW_BAR_MS - waves * (w.LAGOS_RTT_MS - w.RUNNER_RTT_MS)
    assert w.k6_workload()["runnerBarMs"] == w.runner_bar_ms()
    script = (ROOT / "apps/e2e/load/scenarios.js").read_text(encoding="utf-8")
    overview = [ln for ln in script.splitlines() if "overview_ms" in ln and "p(95)" in ln]
    assert len(overview) == 4, overview  # all, XL, and the soak's first and last hour
    assert all("RUNNER_BAR" in ln and "2000" not in ln for ln in overview), overview
    assert "const RUNNER_BAR = MODEL.runnerBarMs" in script


def test_3a_2_k6_reports_one_unloaded_handshake_for_the_round_trip() -> None:
    """The runner's round trip (A12) is read from ``http_req_connecting{kind:setup}``'s max: the
    first request of setup() opens a new connection to the API before any load. A reused
    connection records no connect time and a connect under load waits for the server, so the
    overall median (about 0) and max (inflated) are not the round trip (review of PR #201).
    The sub-metric is in the summary only because a threshold names it; RB-24 step 9 and the
    model's comment read the same value."""
    script = (ROOT / "apps/e2e/load/scenarios.js").read_text(encoding="utf-8")
    thresholds = script.split("const thresholds = {", 1)[1].split("\n}\n", 1)[0]
    assert "'http_req_connecting{kind:setup}': ['max<1000']," in thresholds
    stats = next(ln for ln in script.splitlines() if "summaryTrendStats" in ln)
    assert "'max'" in stats
    setup = script.split("export function setup() {", 1)[1]
    first = next(ln for ln in setup.splitlines() if "http." in ln)
    assert "${BASE}/readyz" in first and "kind: 'setup'" in first
    runbook = (ROOT / "docs/11g_runbooks_and_operational_readiness.md").read_text(encoding="utf-8")
    step9 = runbook.split("\n9. **Load test, then spike.**", 1)[1].split("\n10. ", 1)[0]
    assert "`http_req_connecting{kind:setup}`" in step9 and "`max`" in step9
    model = (ROOT / "apps/api/src/cloudoptics/perf/workload.py").read_text(encoding="utf-8")
    a12 = model.split("#: A12:", 1)[1].split("RUNNER_RTT_MS = ", 1)[0]
    assert "http_req_connecting{kind:setup}" in a12 and "median" not in a12
