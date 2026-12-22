"""Ranking and the recommendation gates (plan Task 23, ADR-024 §4.9)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.payback import PaybackRange
from cloudoptics.costmap.deploy.rank import order, per_day, recommend
from cloudoptics.costmap.deploy.replatform import OptionEval
from cloudoptics.costmap.deploy.types import Range
from cloudoptics.costmap.report.copy import (
    REASON_TEXT,
    REPLATFORM_COULDNT_CHECK,
    TUNE_REASON,
    status_driven_text,
)

PASS = GateResult("pass", Decimal("0.02"), Decimal(1), None)
FAIL = GateResult("fail", Decimal("0.30"), Decimal(1), "eps")
NOT_JUDGED = GateResult("not_judged", None, Decimal(0), "no_bill_lines")
BANNED = ("finops", "topology", "allocation key", "showback", "monte carlo", "p50", "missing")


def rng(p10: str, p50: str, p90: str) -> Range:
    return Range(Decimal(p10), Decimal(p50), Decimal(p90))


def ev(option: str = "ecs_fargate", **over: Any) -> OptionEval:
    base: dict[str, Any] = {
        "workload_id": "wl:a",
        "option_id": option,
        "variant": "x86_64",
        "move_id": "M24",
        "status": "listed",
        "reason_key": None,
        "list_month_usd": Decimal(50),
        "effective_month_usd": Decimal(50),
        "saving": rng("10", "20", "30"),
        "one_off": rng("100", "200", "300"),
        "payback": PaybackRange(Decimal(3), Decimal(5), Decimal(9), Decimal(0)),
        "break_even": None,
        "vetoes": (),
        "confidence": "high",
        "before_you_move": (),
        "review_needed": False,
        "effort_days": (5.0, 10.0, 20.0),
    }
    base.update(over)
    return OptionEval(**base)


@dataclass(frozen=True)
class Tune:
    """Stands in for Task 19's ``MoveEval`` (the fields ``order`` reads)."""

    move_id: str
    saving: Range | None
    effort_days: tuple[float, float, float] | None


def test_gate_fail_suppresses_replatform_keeps_tune() -> None:
    evals = [ev(), ev("ecs_express_mode")]
    for gate in (FAIL, NOT_JUDGED):
        got = recommend(evals, gate, day_rate_set=False, review_on=True)
        assert [e.status for e in got] == ["listed", "listed"]
        assert {e.reason_key for e in got} == {"gate_failed"}
        assert not any(e.review_needed for e in got)
    tune = [Tune("M14", rng("5", "10", "15"), (1.0, 1.0, 2.0))]
    kept, _ = order(tune, recommend(evals, FAIL, day_rate_set=False, review_on=True))
    assert kept == tune  # the stay-and-tune moves are untouched by a failed gate


def test_low_confidence_never_recommended() -> None:
    got = recommend([ev(confidence="low")], PASS, day_rate_set=False, review_on=False)
    assert (got[0].status, got[0].reason_key) == ("listed", "low_confidence")
    got = recommend(
        [ev(confidence="low", reason_key="not_enough_history")], PASS, False, review_on=False
    )
    assert got[0].reason_key == "not_enough_history"
    got = recommend([ev(confidence="medium")], PASS, day_rate_set=False, review_on=False)
    assert got[0].status == "recommended"


def test_one_recommendation_per_workload() -> None:
    evals = [
        ev("ecs_fargate", saving=rng("10", "40", "50"), effort_days=(5.0, 10.0, 20.0)),  # 4/day
        ev("ecs_express_mode", saving=rng("10", "30", "50"), effort_days=(2.0, 5.0, 9.0)),  # 6
        ev("lambda_event", move_id="M25", saving=rng("1", "6", "9"), effort_days=(1, 1, 2)),  # 6
        ev("ecs_fargate", workload_id="wl:b"),
    ]
    got = recommend(evals, PASS, day_rate_set=False, review_on=False)
    rec = [(e.workload_id, e.option_id) for e in got if e.status == "recommended"]
    # Highest P50 saving per engineer-day; the tie at 6 a day goes to the option id first.
    assert rec == [("wl:a", "ecs_express_mode"), ("wl:b", "ecs_fargate")]
    assert [e.reason_key for e in got if e.status == "listed"] == ["lower_ranked"] * 2
    assert per_day(rng("1", "6", "9"), (1, 1, 2)) == Decimal(6)


def test_m31_shown_even_when_dearer() -> None:
    dearer = ev(
        "ecs_express_mode",
        move_id="M31",
        saving=rng("-30", "-12.5", "-5"),
        payback=PaybackRange(None, None, None, Decimal(1)),
        confidence="medium",
    )
    (got,) = recommend([dearer], PASS, day_rate_set=True, review_on=False)
    assert got.status == "recommended" and got.reason_key == "status_driven"
    text = status_driven_text(f"{-got.saving.p50:.2f}")  # type: ignore[union-attr]
    assert "12.50 a month more" in text
    assert "App Runner" in REASON_TEXT["status_driven"]
    # #177 review minor 10: say what AWS's page says, no more (apprunner-availability-change).
    for said in (text, REASON_TEXT["status_driven"]):
        assert "AWS doesn't plan to add new features to App Runner" in said
        assert "gets no new features" not in said
    # The gate, veto and confidence conditions still apply to M31.
    (failed,) = recommend([dearer], FAIL, day_rate_set=True, review_on=False)
    assert failed.status == "listed" and failed.reason_key == "gate_failed"
    (low,) = recommend([replace(dearer, confidence="low")], PASS, True, review_on=False)
    assert low.status == "listed"
    blocked = replace(dearer, status="blocked", reason_key="blocked:V-NON-HTTP")
    (still,) = recommend([blocked], PASS, True, review_on=False)
    assert (still.status, still.reason_key) == ("blocked", "blocked:V-NON-HTTP")
    # Any other move that costs more is listed with "costs more".
    (other,) = recommend([replace(dearer, move_id="M24")], PASS, True, review_on=False)
    assert (other.status, other.reason_key) == ("listed", "costs_more")


def test_p10_and_payback_gates() -> None:
    (p10,) = recommend([ev(saving=rng("0", "20", "30"))], PASS, False, review_on=False)
    assert p10.reason_key == "costs_more"
    slow = ev(payback=PaybackRange(Decimal(6), Decimal(13), None, Decimal("0.1")))
    (got,) = recommend([slow], PASS, day_rate_set=True, review_on=False)
    assert got.reason_key == "payback_too_long"
    (no_rate,) = recommend([slow], PASS, day_rate_set=False, review_on=False)
    assert no_rate.status == "recommended"  # payback applies only with a day rate
    never = ev(payback=PaybackRange(Decimal(6), None, None, Decimal("0.6")))
    (got,) = recommend([never], PASS, day_rate_set=True, review_on=False)
    assert got.reason_key == "payback_too_long"


def test_blocked_and_couldnt_keep_their_reason() -> None:
    evals = [
        ev(status="blocked", reason_key="blocked:V-LOCAL-STATE", saving=None),
        ev(status="couldnt_check", reason_key="couldnt_check:answer_q5", saving=None),
        ev(status="couldnt_price", reason_key="couldnt_price:no_sku", saving=None),
    ]
    got = recommend(evals, PASS, day_rate_set=False, review_on=True)
    assert [(e.status, e.reason_key) for e in got] == [(e.status, e.reason_key) for e in evals]


def test_review_needed_only_for_recommended() -> None:
    evals = [ev(), ev("ecs_express_mode", saving=rng("1", "2", "3")), ev(confidence="low")]
    got = recommend(evals, PASS, day_rate_set=False, review_on=True)
    assert [(e.status, e.review_needed) for e in got] == [
        ("recommended", True),
        ("listed", False),
        ("listed", False),
    ]
    off = recommend(evals, PASS, day_rate_set=False, review_on=False)
    assert not any(e.review_needed for e in off)
    stale = [replace(e, review_needed=True) for e in evals]
    assert [e.review_needed for e in recommend(stale, PASS, False, review_on=True)] == [
        True,
        False,
        False,
    ]


def test_order_tune_first_then_replatform() -> None:
    tune = [
        Tune("M14", rng("5", "10", "15"), (1.0, 2.0, 3.0)),  # 5 a day
        Tune("M13", rng("5", "20", "25"), (1.0, 2.0, 3.0)),  # 10 a day
        Tune("M15", None, None),
    ]
    replat = recommend(
        [ev("ecs_fargate", saving=rng("1", "5", "9")), ev("ecs_express_mode")],
        PASS,
        day_rate_set=False,
        review_on=False,
    )
    t, r = order(tune, replat)
    assert [m.move_id for m in t] == ["M13", "M14", "M15"]
    assert r[0].status == "recommended"
    assert order(tune, replat) == order(list(reversed(tune)), list(reversed(replat)))


def test_reason_keys_have_plain_words() -> None:
    for key in (
        "costs_more",
        "gate_failed",
        "not_enough_history",
        "low_confidence",
        "payback_too_long",
        "lower_ranked",
        "status_driven",
    ):
        text = REASON_TEXT[key]
        assert text and not any(w in text.lower() for w in BANNED), key
    assert not any(w in status_driven_text("1.00").lower() for w in BANNED)


def test_one_wording_per_reason_key() -> None:
    """#177 review: a key the tune and replatform cards share reads the same on both, and the
    replatform "history" couldn't-check is the not-enough-history sentence."""
    shared = set(TUNE_REASON) & set(REASON_TEXT)
    assert {"gate_failed", "costs_more", "low_confidence"} <= shared
    for key in shared:
        assert TUNE_REASON[key] == REASON_TEXT[key], key
    assert REPLATFORM_COULDNT_CHECK["history"] == REASON_TEXT["not_enough_history"]


def test_options_without_effort_rank_last() -> None:
    """#177 review minor 4: an option with no effort data (or an effort of 0 days) never gets
    its whole saving as its saving per engineer-day; it ranks after every option with effort,
    however large its saving (fail closed)."""
    assert per_day(rng("100", "900", "1000"), None) == Decimal("-Infinity")
    assert per_day(rng("100", "900", "1000"), (0, 0, 0)) == Decimal("-Infinity")
    evals = [
        ev("ecs_express_mode", saving=rng("100", "900", "1000"), effort_days=None),
        ev("lambda_event", move_id="M25", saving=rng("1", "6", "9"), effort_days=(0, 0, 0)),
        ev("ecs_fargate", saving=rng("1", "5", "9"), effort_days=(2.0, 5.0, 9.0)),
    ]
    got = recommend(evals, PASS, day_rate_set=False, review_on=False)
    assert [e.option_id for e in got if e.status == "recommended"] == ["ecs_fargate"]
    tuned, _ = order([*evals[:2], evals[2]], [])
    assert next(m.option_id for m in tuned) == "ecs_fargate"
