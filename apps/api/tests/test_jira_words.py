"""The issue's words are the web app's (ADR-033 §5): the rule names, evidence labels, undo
sentences and value kinds are read from the web app's source here, so the two cannot drift
apart; and the evidence values are written as the recommendation page writes them."""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cloudoptics.integrations.jira import adf, words
from cloudoptics.platform.settings import get_settings


@pytest.fixture(autouse=True)
def app_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "app_url", "https://app.example")


WEB = Path(__file__).resolve().parents[3] / "apps" / "web" / "src"


def _block(source: str, start: str, end: str = "\n}") -> str:
    at = source.index(start)
    return source[at : source.index(end, at)]


def _record(block: str) -> dict[str, str]:
    pairs = re.findall(r"^\s+(\w+): (?:'([^']*)'|\"([^\"]*)\"),?$", block, re.MULTILINE)
    return {k: a or b for k, a, b in pairs}


def _set(source: str, name: str) -> frozenset[str]:
    block = _block(source, f"const {name} = new Set([", "])")
    return frozenset(re.findall(r"'(\w+)'", block))


def test_the_rule_names_evidence_labels_and_undo_words_match_the_web_app() -> None:
    rules = (WEB / "lib" / "rules.ts").read_text(encoding="utf-8")
    page = (WEB / "pages" / "Recommendations.tsx").read_text(encoding="utf-8")
    assert _record(_block(rules, "export const RULES")) == words.RULES
    assert _record(_block(page, "const EVIDENCE: Record<string, string> = {")) == words.EVIDENCE
    assert _record(_block(page, "const UNDO: Record<")) == words.UNDO
    for name in ("PERCENT", "MONEY", "MONEY_WINDOW", "MONEY_HOUR", "DATES"):
        assert _set(page, name) == getattr(words, name), name


@pytest.fixture
def money() -> Any:
    """USD wording: amounts as billed, no rates needed."""

    class Words:
        def latest(self, usd: float | Decimal) -> str:
            return f"${Decimal(str(usd)):,.2f}"

        def footer(self) -> str:
            return "Amounts in USD, as billed."

    return Words()


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({"kind": "peakCpuPercent", "value": 3.5, "days": 14}, "3.5% over 14 days"),
        ({"kind": "stopSavesUsdMonth", "value": 12}, "$12.00 a month"),
        ({"kind": "extendedSupportUsd", "value": 40, "days": 30}, "$40.00 over 30 days"),
        ({"kind": "billedDays", "value": 9, "days": 30}, "9 of the last 30"),
        ({"kind": "baselineP10UsdHour", "value": 0.42}, "USD 0.42 an hour"),
        ({"kind": "busiestDayNetworkMb", "value": 5, "days": 14}, "5 MB over 14 days"),
        ({"kind": "scheduledHoursPerWeek", "value": 65}, "65 hours a week"),
        ({"kind": "hoursOffPerMonth", "value": 444.6}, "445 hours a month"),
        ({"kind": "hourlyRateUsd", "value": 0.1}, "USD 0.1"),
        ({"kind": "hourlyRateUsd", "value": 1.0}, "USD 1"),
        ({"kind": "standardUsdGbMonth", "value": 0.0230000004}, "USD 0.023"),
        ({"kind": "retrievalUsd", "value": 12.5, "days": 30}, "$12.50 over 30 days"),
        ({"kind": "oneOffUsd", "value": 3}, "$3.00"),
        ({"kind": "iopsUsdMonth", "value": 200}, "$200.00 a month"),
        ({"kind": "feeDays", "value": 22, "days": 30}, "22 of the last 30"),
        ({"kind": "paybackMonths", "value": 1.4}, "1.4 months"),
        # Whole floats as JavaScript writes them (review of #224, round 4: N-r4-1).
        ({"kind": "paybackMonths", "value": 3.0}, "3 months"),
        ({"kind": "storedGb", "value": 2040.0}, "2040"),
        ({"kind": "storedGb", "value": 2040.5}, "2040.5"),
        ({"kind": "lowerTierGb", "value": 0.0, "days": 30}, "0 over 30 days"),
        ({"kind": "peakCpuPercent", "value": 12.0, "days": 14}, "12% over 14 days"),
        ({"kind": "feeDays", "value": 22.0, "days": 30}, "22 of the last 30"),
        ({"kind": "baselineP10UsdHour", "value": 2.0}, "USD 2 an hour"),
        ({"kind": "busiestDayNetworkMb", "value": 5.0, "days": 14}, "5 MB over 14 days"),
        ({"kind": "scheduledHoursPerWeek", "value": 65.0}, "65 hours a week"),
        ({"kind": "monitoredObjects", "value": 8000000}, "8,000,000"),
        (
            {"kind": "bucketVersioning", "value": "unknown"},
            "Not on the bill: the first steps check it",
        ),
        # The second set of rules from the bill (ADR-031, #235).
        ({"kind": "storageUsd", "value": 41.4, "days": 30}, "$41.40 over 30 days"),
        ({"kind": "throughputUsd", "value": 12.5, "days": 30}, "$12.50 over 30 days"),
        ({"kind": "provisionedConcurrencyUsd", "value": 108, "days": 30}, "$108.00 over 30 days"),
        (
            {"kind": "capacityCommitment", "value": "unknown"},
            "Not on the bill: the first steps check it",
        ),
        (
            {"kind": "provisionedGbSeconds", "value": 25920000.4, "days": 30},
            "25,920,000 over 30 days",
        ),
        ({"kind": "provisionedGbSeconds", "value": 1234.5}, "1,235"),
        ({"kind": "provisionedRequestGbSeconds", "value": 0, "days": 30}, "0 over 30 days"),
        ({"kind": "volumeGib", "value": 500.0}, "500"),
        ({"kind": "streamMode", "value": "ON_DEMAND"}, "ON_DEMAND"),
        ({"kind": "dataWritten", "value": 0, "days": 30}, "0 over 30 days"),
        ({"kind": "nonProduction", "value": "tag env=dev"}, "tagged env=dev"),
        ({"kind": "nonProduction", "value": "name staging-db"}, "named staging-db"),
        ({"kind": "created", "value": "2026-03-04T10:00:00Z"}, "4 Mar 2026"),
        ({"kind": "computeOptimizer", "value": "OverProvisioned"}, "over provisioned"),
        ({"kind": "state", "value": "stopped", "sinceDays": 40.4}, "stopped for 40 days"),
        ({"kind": "state", "value": None}, "not known"),
        ({"kind": "unknownKind", "value": True}, "True"),
    ],
)
def test_evidence_values_read_as_on_the_page(item: dict[str, Any], expected: str, money) -> None:  # type: ignore[no-untyped-def]
    assert words.evidence_value(item, money) == expected


def test_the_issue_view_of_a_recommendation(money) -> None:  # type: ignore[no-untyped-def]
    rec = SimpleNamespace(
        id="00000000-0000-4000-8000-000000000001",
        rule_id="R4_idle_ec2",
        provider="aws",
        account_id="111122223333",
        region_id="eu-west-2",
        resource_id="i-0abc",
        title="Stop the idle server i-0abc",
        cost_now_usd_month=Decimal("30"),
        cost_after_usd_month=Decimal("2.5"),
        savings_usd_month=Decimal("27.5"),
        savings_basis="effective_rate",
        reversibility="reversible",
        evidence=[{"kind": "peakCpuPercent", "value": 2, "days": 14}, "not a dict"],
        fix={"steps": ["aws ec2 stop-instances"], "console": {"url": "x", "steps": ["Open EC2"]}},
    )
    view = words.issue_view(rec, money, "https://app.example/recommendations/1")
    assert view.rule_name == "Idle server"
    assert (view.saving, view.cost_now, view.cost_after) == ("$27.50", "$30.00", "$2.50")
    assert view.basis == "Worked out at your own AWS rate. Amounts in USD, as billed."
    assert view.steps == ["Open EC2"]  # the console clicks: no checklist, never the commands
    assert view.evidence == [("Highest CPU use", "2% over 14 days")]
    assert view.where == "AWS account 111122223333, eu-west-2, i-0abc"
    assert view.undo == words.UNDO["reversible"]
    assert adf.problems(adf.description(view)) == []
    # An unknown rule shows its id; no steps at all leave the pointer to Cloudoptics.
    other = SimpleNamespace(**{**rec.__dict__, "rule_id": "X9_new", "fix": {}, "provider": "x"})
    view = words.issue_view(other, money, "https://app.example/recommendations/1")
    assert view.rule_name == "X9_new" and view.steps == []
    assert view.where.startswith("Account 111122223333")


#: The customer words standard (S45): the web app's list (apps/web/scripts/check-bundle-size.mjs
#: ``BANNED``), here for what Cloudoptics writes into Jira.
BANNED = [
    re.compile(r"finops", re.I),
    re.compile(r"topology", re.I),
    re.compile(r"allocation\s+key", re.I),
    re.compile(r"showback", re.I),
    re.compile(r"monte\s+carlo", re.I),
    re.compile(r"\bP50\b"),
]


def test_no_banned_customer_word_in_what_goes_to_jira(money) -> None:  # type: ignore[no-untyped-def]
    fixed = [
        *words.RULES.values(),
        *words.UNDO.values(),
        *words.EVIDENCE.values(),
        *words.ACCOUNT.values(),
        *words.BASIS.values(),
        adf.FALLBACK_SUMMARY,
        adf.LINK_TEXT,
    ]
    for rule_id in words.RULES:
        rec = SimpleNamespace(
            id="00000000-0000-4000-8000-000000000001",
            rule_id=rule_id,
            provider="aws",
            account_id="111122223333",
            region_id="eu-west-2",
            resource_id="r-1",
            title="A title",
            cost_now_usd_month=Decimal("3"),
            cost_after_usd_month=Decimal("1"),
            savings_usd_month=Decimal("2"),
            savings_basis="list_price",
            reversibility="reversible",
            evidence=[{"kind": kind, "value": 1} for kind in words.EVIDENCE],
            fix={"checklist": ["Do it"]},
        )
        view = words.issue_view(rec, money, "https://app.example/recommendations/1")
        fixed.append(str(adf.description(view)))
    text = "\n".join(str(t) for t in fixed)
    assert [p.pattern for p in BANNED if p.search(text)] == []
