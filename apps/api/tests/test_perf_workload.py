"""The workload model (ADR-028 §2): every derived number follows from the quoted ones."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cloudoptics.perf import workload as w

# The performance tests (3a-2).
# CI runs this module's tests alone in the timing shard (docs/11f §1.7).
pytestmark = pytest.mark.timing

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


def test_3a_2_k6_reads_the_round_trip_past_the_cdn_edge() -> None:
    """Staging is served through App Platform's built-in Cloudflare CDN, so a TCP connect
    (``http_req_connecting``) ends at the nearest edge and reads a few ms, not London. The
    runner's round trip to the app (A12) is read from the time to first byte of setup()'s
    unloaded requests: ``http_req_waiting{kind:setup}``'s min (review of PR #201, nit A). The
    sub-metric is in the summary only because a threshold names it; RB-24 step 9, the model's
    comment and the k6 README read the same value."""
    script = (ROOT / "apps/e2e/load/scenarios.js").read_text(encoding="utf-8")
    thresholds = script.split("const thresholds = {", 1)[1].split("\n}\n", 1)[0]
    assert "'http_req_waiting{kind:setup}': ['min<1000']," in thresholds
    assert "http_req_connecting" not in thresholds
    stats = next(ln for ln in script.splitlines() if "summaryTrendStats" in ln)
    assert "'min'" in stats
    # setup() sends /readyz, then /v1/me per test user, all tagged setup; nothing else is.
    setup = script.split("export function setup() {", 1)[1].split("\n}\n", 1)[0]
    calls = [ln for ln in setup.splitlines() if "http.get(`${BASE}" in ln]
    assert len(calls) == 2 and "/readyz" in calls[0] and "/v1/me" in calls[1]
    assert all("kind: 'setup'" in ln for ln in calls)
    assert script.count("kind: 'setup'") == len(calls)
    runbook = (ROOT / "docs/11g_runbooks_and_operational_readiness.md").read_text(encoding="utf-8")
    step9 = runbook.split("\n9. **Load test, then spike.**", 1)[1].split("\n10. ", 1)[0]
    assert "`http_req_waiting{kind:setup}`, its `min`" in step9 and "Cloudflare" in step9
    model = (ROOT / "apps/api/src/cloudoptics/perf/workload.py").read_text(encoding="utf-8")
    a12 = model.split("#: A12:", 1)[1].split("RUNNER_RTT_MS = ", 1)[0]
    assert "http_req_waiting{kind:setup}" in a12 and "Cloudflare" in a12
    readme = (ROOT / "apps/e2e/load/README.md").read_text(encoding="utf-8")
    assert "http_req_waiting{kind:setup}" in readme and "http_req_connecting" not in readme


def test_3a_2_rb_24_runs_load_3x_at_a_months_end_once() -> None:
    """CI's gate runs on a fixed day (24 Dec 2026), and the Overview reads more as the month
    fills, so the staging run records the day of the month with the XL Overview's slowest load
    and runs load-3x in a month's last 3 days at least once before the pilot (review of PR
    #201, nit B; ADR-028 §4.2)."""
    runbook = (ROOT / "docs/11g_runbooks_and_operational_readiness.md").read_text(encoding="utf-8")
    step9 = runbook.split("\n9. **Load test, then spike.**", 1)[1].split("\n10. ", 1)[0]
    assert "**Record the day of the month** next to `overview_ms{tier:xl}`" in step9
    assert "in a month's last 3 days at least once before the pilot" in step9


def test_3a_2c_k6_loads_the_xl_overview_on_its_own_before_any_load() -> None:
    """RB-24 judges the XL workspace's cold first load on staging (founder decision 24 Dec 2026:
    up to about 2.4 s of database time). ``overview_ms{tier:xl}`` under load is end to end and
    queued behind other requests, and its first iteration need not be the first read of the XL
    data. So setup() loads the XL Overview twice once every user is signed in and before any
    load: ``view:first`` and ``view:second`` (the same data warm, for comparison). load-3x holds
    the first to 2,400 ms plus three waves of the runner's round trip and the app's own time
    (review of PR #205, nit 1)."""
    from cloudoptics.perf import gate as g

    waves = len(w.PAGES["overview"])
    assert w.XL_COLD_ACCEPTED_MS == g.XL_COLD_ACCEPTED_MS == 2_400
    assert w.APP_MS_PER_WAVE == g.APP_MS_PER_WAVE == 50
    assert w.xl_first_bar_ms() == 2_400 + waves * (w.RUNNER_RTT_MS + w.APP_MS_PER_WAVE) == 2_760
    assert w.k6_workload()["xlFirstBarMs"] == w.xl_first_bar_ms()
    script = (ROOT / "apps/e2e/load/scenarios.js").read_text(encoding="utf-8")
    setup = script.split("export function setup() {", 1)[1].split("\n}\n", 1)[0]
    signed_in = setup.index("sessions[email] = session")
    first, second = setup.index("{ view: 'first' }"), setup.index("{ view: 'second' }")
    assert signed_in < first < second < setup.index("return { sessions }")
    assert setup.count("xlSetupMs.add(loadPage(headers, 'overview', XL[0])") == 2
    assert (
        "thresholds['xl_setup_overview_ms{view:first}'] = [SCENARIO === 'load-3x' ? "
        "`max<${MODEL.xlFirstBarMs}` : 'max<60000']" in script
    )
    assert "thresholds['xl_setup_overview_ms{view:second}'] = ['max<60000']" in script
    # The two setup views stay out of overview_ms: only the load's own page views go there.
    assert script.count("overviewMs.add(") == 1
    view = script.split("function view(data, page, ws) {", 1)[1].split("\n}\n", 1)[0]
    assert "overviewMs.add(" in view


def test_3a_2c_rb_24_reads_the_xl_cold_first_load_from_setups_first_view() -> None:
    """RB-24 step 9 makes load-3x the first run that reads the XL workspace after the seed and
    reads its cold first load from ``xl_setup_overview_ms{view:first}`` next to the warm
    second view; step 11.5 and ADR-028 call ``overview_ms{tier:xl}``'s max under load what it
    is, end to end with network and queueing, a conservative upper bound (review of PR #205)."""
    runbook = (ROOT / "docs/11g_runbooks_and_operational_readiness.md").read_text(encoding="utf-8")
    step7 = runbook.split("\n7. **Seed staging**", 1)[1].split("\n8. ", 1)[0]
    assert "writes the XL workspace first" in step7
    step9 = runbook.split("\n9. **Load test, then spike.**", 1)[1].split("\n10. ", 1)[0]
    assert "the first run after step 7" in step9
    assert "`xl_setup_overview_ms{view:first}`" in step9
    assert "`xl_setup_overview_ms{view:second}`" in step9
    done = runbook.split("5. **3a-2 is done only when both hold:**", 1)[1].split("\n", 1)[0]
    assert "`xl_setup_overview_ms{view:first}`" in done and "conservative upper bound" in done
    adr = (ROOT / "docs/adr/028-load-and-soak-testing.md").read_text(encoding="utf-8")
    cold = adr.split("#### 7.3 The XL workspace, cold (decided)", 1)[1].split("\n####", 1)[0]
    assert "`xl_setup_overview_ms{view:first}`" in cold and "conservative upper bound" in cold
