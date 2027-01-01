"""The workload model for the stage 3a load test (ADR-028 §2, with the arithmetic and sources).

Every number here is either quoted from a document (``Source``) or an assumption the founder
is asked to confirm (``Assumption``, ids A1 to A8 in ADR-028). ``model()`` derives expected
volume (E) and 3 times expected volume (3x) from them; ``k6_workload()`` is what the k6
scenarios read (``apps/e2e/load/workload.json``, checked in CI to equal this module).
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

# --- quoted from the documents ----------------------------------------------------------------
#: PRD v2 §3: "a startup of 5 to 100 people spending about $500 to $50,000 a month on AWS".
SPEND_MIN_USD = 500
SPEND_MAX_USD = 50_000
#: PRD v2 §2 "Growth": "50 or more" paying workspaces 6 months after launch.
PAYING_WORKSPACES = 50
#: PRD v2 §7: the Free plan is "Cloud spend under about $2,500 a month".
FREE_UNDER_USD = 2_500
#: PRD v1 (docs/06) AS3: typical design partner "≤ 20 accounts".
MAX_ACCOUNTS = 20
#: PRD v2 §8: "13 months of data"; "3 times expected volume"; "under 2 seconds".
MONTHS = 13
VOLUME_FACTOR = 3
OVERVIEW_BAR_MS = 2_000

# --- assumptions for the founder to confirm (ADR-028 §2.3) ------------------------------------
#: A1: spend is spread evenly on a log scale between $500 and $50,000 (as many $500-$5,000
#: workspaces as $5,000-$50,000 ones). Five tiers, one per fifth of that range.
TIERS = 5
#: A2: people who use Cloudoptics per workspace (founder, CTO, DevOps, finance: PRD v2 §3).
USERS_PER_WORKSPACE = 4
#: A3: share of users who open Cloudoptics in the busiest hour of the week (Monday morning,
#: when the weekly review arrives: REV-AC1).
PEAK_HOUR_ACTIVE_SHARE = 0.25
#: A4: pages opened per visit, and which pages (the Overview is where every visit lands).
PAGES_PER_SESSION = 2.5
PAGE_MIX = {"overview": 0.40, "costs": 0.25, "recommendations": 0.20, "forecast": 0.15}
#: A5: the busiest minute carries this many times the busiest hour's average minute.
PEAK_MINUTE_FACTOR = 3
#: A6: cost lines a day (rows of ``cost_daily``: account x service x region x usage type x
#: charge category x tag set) at the two ends of the spend range: one account with about 30
#: lines at $500, and 20 accounts with about 80 lines each at $50,000. Lines grow as a power
#: of spend between them. To be checked against the first pilot bill (owner action).
LINES_AT_MIN = 30
LINES_PER_ACCOUNT_AT_MAX = 80
#: A7: open recommendations per AWS account.
RECOMMENDATIONS_PER_ACCOUNT = 8
#: A8: share of workspaces with startup credits (a balance entered, credit lines on the bill).
CREDITS_SHARE = 0.3

#: Days in 13 months: the current month so far plus the 12 before it (worst case 31 + 365).
DAYS_13_MONTHS = 396


def lines_exponent() -> float:
    """``b`` in lines = LINES_AT_MIN * (spend / SPEND_MIN) ** b, fitted to both ends (A6)."""
    high = MAX_ACCOUNTS * LINES_PER_ACCOUNT_AT_MAX
    return math.log(high / LINES_AT_MIN) / math.log(SPEND_MAX_USD / SPEND_MIN_USD)


def lines_per_day(spend_usd: float) -> int:
    """Cost lines a day for a workspace spending ``spend_usd`` a month (A6)."""
    return max(1, round(float(LINES_AT_MIN * (spend_usd / SPEND_MIN_USD) ** lines_exponent())))


def accounts_for(spend_usd: float) -> int:
    """AWS accounts: 1 at $500 rising on the same log scale to 20 at $50,000 (AS3)."""
    position = math.log(spend_usd / SPEND_MIN_USD) / math.log(SPEND_MAX_USD / SPEND_MIN_USD)
    return min(MAX_ACCOUNTS, max(1, round(float(MAX_ACCOUNTS**position))))


def tier_spend(index: int) -> int:
    """Monthly spend of tier ``index`` (0-based): the middle, on a log scale, of its fifth of
    the range (A1), rounded to $100."""
    ratio = SPEND_MAX_USD / SPEND_MIN_USD
    return int(round(SPEND_MIN_USD * ratio ** ((index + 0.5) / TIERS), -2))


def paying_share() -> float:
    """Share of workspaces above the Free plan's limit when spend is log-uniform (A1)."""
    below = math.log(FREE_UNDER_USD / SPEND_MIN_USD) / math.log(SPEND_MAX_USD / SPEND_MIN_USD)
    return 1 - below


@dataclass(frozen=True)
class Tier:
    name: str
    spend_usd_month: int
    accounts: int
    lines_per_day: int
    users: int
    open_recommendations: int

    @property
    def rows_13_months(self) -> int:
        return self.lines_per_day * DAYS_13_MONTHS


def tiers() -> tuple[Tier, ...]:
    out = []
    for i in range(TIERS):
        spend = tier_spend(i)
        accounts = accounts_for(spend)
        out.append(
            Tier(
                name=f"t{i + 1}",
                spend_usd_month=spend,
                accounts=accounts,
                lines_per_day=lines_per_day(spend),
                users=USERS_PER_WORKSPACE,
                open_recommendations=RECOMMENDATIONS_PER_ACCOUNT * accounts,
            )
        )
    return tuple(out)


def xl_tier() -> Tier:
    """The largest expected customer ($50,000 a month, 20 accounts) with 3 times its cost
    lines: §8's "3 times expected volume" read for one workspace. Its 13 months are what the
    performance gate times."""
    lines = VOLUME_FACTOR * lines_per_day(SPEND_MAX_USD)
    return Tier(
        name="xl",
        spend_usd_month=VOLUME_FACTOR * SPEND_MAX_USD,
        accounts=MAX_ACCOUNTS,
        lines_per_day=lines,
        users=USERS_PER_WORKSPACE,
        open_recommendations=VOLUME_FACTOR * RECOMMENDATIONS_PER_ACCOUNT * MAX_ACCOUNTS,
    )


def expected_workspaces() -> int:
    """E: the 50 paying workspaces of PRD v2 §2 plus the free ones beside them (A1), rounded
    up to a whole number per tier."""
    total = PAYING_WORKSPACES / paying_share()
    return math.ceil(total / TIERS) * TIERS


@dataclass(frozen=True)
class Volume:
    """One level of volume: ``E`` (expected) or ``3x``."""

    label: str
    workspaces: int
    users: int
    cost_rows_13_months: int
    peak_hour_page_views: float
    peak_minute_page_views: float
    peak_minute_requests: float


def _len(page: str) -> int:
    return sum(len(w) for w in PAGES[page])


def requests_per_page_view() -> float:
    return sum(PAGE_MIX[p] * _len(p) for p in PAGE_MIX)


def volume(factor: int) -> Volume:
    workspaces = expected_workspaces() * factor
    per_tier = workspaces // TIERS
    users = workspaces * USERS_PER_WORKSPACE
    hour = users * PEAK_HOUR_ACTIVE_SHARE * PAGES_PER_SESSION
    minute = hour / 60 * PEAK_MINUTE_FACTOR
    return Volume(
        label="E" if factor == 1 else f"{factor}x",
        workspaces=workspaces,
        users=users,
        cost_rows_13_months=sum(t.rows_13_months * per_tier for t in tiers()),
        peak_hour_page_views=hour,
        peak_minute_page_views=minute,
        peak_minute_requests=minute * requests_per_page_view(),
    )


# --- the pages k6 opens: the requests each page sends, in the order the browser sends them ----
# Waves: requests in one wave go out together (TanStack Query starts them on mount); a wave
# waits for the one before (the Overview's charts wait for the summary). From apps/web/src:
# pages/Workspace.tsx (Overview, useWorkspace, useMoney), pages/Costs.tsx,
# pages/Recommendations.tsx, pages/Forecast.tsx; the 30 s staleTime (main.tsx) keeps /me, the
# workspace and its connections from the landing page.
Request = tuple[str, str, str]  # (name, path under /v1/tenants/{t} or absolute, kind)
PAGES: dict[str, list[list[Request]]] = {
    "overview": [
        [("me", "/v1/me", "api")],
        [
            ("tenant", "", "api"),
            ("connections", "/connections", "api"),
            ("fx", "/fx/current", "api"),
            ("summary", "/costs/summary", "cost"),
            ("recommendation-summary", "/recommendations/summary", "api"),
            ("credits", "/costs/credits", "cost"),
        ],
        [
            ("daily", "/costs/daily?days=30", "cost"),
            ("breakdown", "/costs/breakdown?dimension=service&limit=8", "cost"),
            ("changes", "/costs/changes", "cost"),
        ],
    ],
    "costs": [
        [
            ("months", "/costs/months", "cost"),
            ("daily", "/costs/daily?days=30", "cost"),
            ("breakdown-25", "/costs/breakdown?dimension=service&limit=25", "cost"),
            ("credits", "/costs/credits", "cost"),
        ]
    ],
    "recommendations": [
        [
            ("recommendations", "/recommendations?status=open", "api"),
            ("recommendation-summary", "/recommendations/summary", "api"),
        ]
    ],
    "forecast": [[("forecast", "/costs/forecast", "cost"), ("changes", "/costs/changes", "cost")]],
}

#: The requests whose SQL the performance gate times: one Overview, as a browser loads it.
OVERVIEW: list[Request] = [r for wave in PAGES["overview"] for r in wave]

#: A9: one network round trip from Lagos to the London region (staging and production run in
#: DigitalOcean's lon region), per wave of the Overview's requests.
LAGOS_RTT_MS = 150
#: A12: one round trip from the runner k6 runs on to the app in London. A GitHub-hosted runner's
#: log says "Cloud: Azure, Region: eastus2" (CI run 51588978624); about 70 ms to London (review
#: of PR #201). GitHub's docs name no region, so RB-24 step 9 reads it back from the run's
#: ``http_req_waiting{kind:setup}`` min: time to first byte of setup()'s unloaded requests, which
#: pass the nearest Cloudflare edge (App Platform's built-in CDN) on their way to London; a small
#: over-estimate, since it includes the request's own time in the app. A TCP connect ends at the
#: edge, so ``http_req_connecting`` cannot show it.
RUNNER_RTT_MS = 70
#: The app's own work per wave of the Overview (sign-in check, membership, rate limit, JSON;
#: ADR-028 §4.2).
APP_MS_PER_WAVE = 50
#: Founder decision 24 Dec 2026 (ADR-028 §7.3): the XL workspace's cold first Overview may take up
#: to about 2.4 s of database time.
XL_COLD_ACCEPTED_MS = 2_400
#: ADR-029 §9: in load-3x the p95 of a request's wait for its database connection (the API's
#: ``Server-Timing: db-wait``) stays under the wait the API itself warns about
#: (``platform/db.py`` DB_WAIT_WARN_MS; a test keeps the two equal).
DB_WAIT_P95_MS = 250


def runner_bar_ms() -> int:
    """The Overview bar as k6 measures it from a runner: 2 s less the extra round trips a
    Lagos user waits for over the Overview's waves, rounded down to 50 ms (1,750 ms)."""
    waves = len(PAGES["overview"])
    bar = OVERVIEW_BAR_MS - waves * (LAGOS_RTT_MS - RUNNER_RTT_MS)
    return bar // 50 * 50


def xl_first_bar_ms() -> int:
    """The XL workspace's cold first Overview as k6 measures it from a runner (RB-24 step 9):
    the accepted 2.4 s of database time plus, per wave, the runner's round trip and the app's
    own work (2,760 ms). End to end it can only be longer than the database's share, so a
    first view within this bar keeps the database within the accepted figure."""
    return XL_COLD_ACCEPTED_MS + len(PAGES["overview"]) * (RUNNER_RTT_MS + APP_MS_PER_WAVE)


def k6_workload() -> dict[str, Any]:
    """What ``apps/e2e/load/scenarios.js`` reads: rates per minute for each scenario, the page
    mix and the pages' requests. Rounded up to whole page views a minute (k6 rates are
    integers) so the test never runs below the model."""
    e, x3 = volume(1), volume(VOLUME_FACTOR)
    return {
        "source": "apps/api/src/cloudoptics/perf/workload.py (ADR-028); regenerate with "
        "`uv run python -m cloudoptics.perf.workload --write`",
        "overviewBarMs": OVERVIEW_BAR_MS,
        "runnerBarMs": runner_bar_ms(),
        "xlFirstBarMs": xl_first_bar_ms(),
        "dbWaitP95Ms": DB_WAIT_P95_MS,
        "pageMix": PAGE_MIX,
        "pages": {
            page: [[{"name": n, "path": p, "kind": k} for n, p, k in wave] for wave in waves]
            for page, waves in PAGES.items()
        },
        "rates": {
            # Page views a minute.
            "expectedPeakHour": math.ceil(e.peak_hour_page_views / 60),
            "expectedPeakMinute": math.ceil(e.peak_minute_page_views),
            "load3xPeakMinute": math.ceil(x3.peak_minute_page_views),
        },
        "tiers": [asdict(t) for t in (*tiers(), xl_tier())],
        "volume": {"E": asdict(e), "3x": asdict(x3)},
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="write apps/e2e/load/workload.json")
    args = parser.parse_args(argv)
    text = json.dumps(k6_workload(), indent=2, sort_keys=True) + "\n"
    if args.write:
        root = Path(__file__).resolve().parents[5]
        (root / "apps" / "e2e" / "load" / "workload.json").write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    from cloudoptics.platform import logs

    logs.install()  # a console or CI log: ids and error types only (platform/logs.py)
    raise SystemExit(main())
