"""#177 review fixes (22 Dec 2026): re-platform money, break-even, vetoes and front doors."""

from __future__ import annotations

import itertools
import json
import math
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
from deploy_helpers import TODAY
from hypothesis import example, given, settings
from hypothesis import strategies as st
from test_deploy_replatform import PASS, by, ctx, run

from cloudoptics.costmap.deploy.breakeven import BreakEven, Crossing, break_even
from cloudoptics.costmap.deploy.commitments import Day
from cloudoptics.costmap.deploy.rank import recommend
from cloudoptics.costmap.deploy.replatform import OptionEval, _agreeing, couldnt_check_text
from cloudoptics.costmap.deploy.types import K_GRID, Held, Range
from cloudoptics.costmap.deploy.vetoes import confidence_cap

ENDS = datetime(2027, 12, 31, tzinfo=UTC)
SHARE = Decimal("0.7")


def _days(cid: str, freed: str, absorb: str) -> tuple[Day, ...]:
    return tuple(
        Day(Decimal(freed), Decimal(absorb), Decimal(0), cid, TODAY - timedelta(days=i))
        for i in range(1, 31)
    )


#: Carries over to Fargate (§4.6): a Compute Savings Plan.
CARRIED = Held("sp-c", "compute_sp", Decimal("1"), ENDS, None, None)
#: Never carries over to Fargate: an EC2 Instance Savings Plan.
NOT_CARRIED = Held("sp-e", "ec2_instance_sp", Decimal("1"), ENDS, "t3", "us-east-1")
#: The bill's present discount a month: effective 100 below list.
BILL = {"effective_cost_usd": Decimal("400"), "list_cost_usd": Decimal("500")}


def _m24(held: tuple[Held, ...], days: tuple[Day, ...], bill: dict[str, Decimal] | None):
    c = replace(ctx(bill=bill), held=held)
    return by(run(c, days=days, observed_share=SHARE), "M24", "ecs_fargate", "x86_64")[0]


# --- B1: the present's commitment discount (decided: fail closed) ------------------------------


def test_live_commitment_without_present_bill_is_couldnt_check() -> None:
    """A live held commitment, carried or not, with no bill figures for the present: the
    saving can't be fair to the present, so the option is couldn't-check with a fix."""
    for held, cid in ((CARRIED, "sp-c"), (NOT_CARRIED, "sp-e")):
        e = _m24((held,), _days(cid, "3", "3"), None)
        assert e.status == "couldnt_check", (cid, e.status, e.reason_key)
        assert e.reason_key == "couldnt_check:present_discount"
        assert e.saving is None
        text = couldnt_check_text("present_discount")
        assert "bill" in text and "clears" in text


def test_ended_commitment_needs_no_present_bill() -> None:
    gone = replace(CARRIED, ends_at=datetime(2026, 12, 1, tzinfo=UTC))
    e = _m24((gone,), _days("sp-c", "3", "3"), None)
    assert e.status != "couldnt_check" or e.reason_key != "couldnt_check:present_discount"


def test_carried_commitment_with_bill_moves_saving_by_both_discounts() -> None:
    """Saving = present at list + the bill's discount - (alternative at list + adj): the
    present's discount (mutation C) and the alternative's (mutation E) each show."""
    base = _m24((), (), None)
    got = _m24((CARRIED,), _days("sp-c", "1", "1"), BILL)
    assert base.saving is not None and got.saving is not None
    assert got.effective_month_usd is not None and got.list_month_usd is not None
    adj = got.effective_month_usd - got.list_month_usd
    assert adj < 0  # the carried plan covers part of the alternative
    want = base.saving.p50 + Decimal(-100) - adj
    assert abs(got.saving.p50 - want) < Decimal("0.05"), (got.saving.p50, want, adj)


def test_non_carried_commitment_with_bill_loses_the_freed_commitment() -> None:
    base = _m24((), (), None)
    got = _m24((NOT_CARRIED,), _days("sp-e", "3", "0"), BILL)
    assert base.saving is not None and got.saving is not None
    assert got.effective_month_usd is not None and got.list_month_usd is not None
    adj = got.effective_month_usd - got.list_month_usd
    assert adj > 0  # the freed commitment is lost: the alternative pays it
    want = base.saving.p50 + Decimal(-100) - adj
    assert abs(got.saving.p50 - want) < Decimal("0.05"), (got.saving.p50, want, adj)


def test_front_door_is_never_covered_by_a_carried_commitment() -> None:
    """#177 verify N1: the ALB in front is never commitment-eligible, so it adds its list cost
    and changes nothing a carried plan covers. A large carried plan (room is the binding
    limit) moves the alternative's month by the same amount with and without the ALB; with
    the eligible share worked out on the function alone but applied to a list P50 that holds
    the ALB, the plan covered the ALB too (effective $91.25 where $107.50 is right)."""
    from test_deploy_replatform import ALB_ID, asg_config

    def m24(present, front):  # type: ignore[no-untyped-def]
        c = replace(ctx(present=present, front=front, bill=BILL), held=(CARRIED,))
        days = _days("sp-c", "3", "3")
        e = by(run(c, days=days, observed_share=SHARE), "M24", "ecs_fargate", "x86_64")[0]
        assert e.effective_month_usd is not None and e.list_month_usd is not None
        return e.effective_month_usd, e.effective_month_usd - e.list_month_usd

    door_eff, door_adj = m24(asg_config(), (ALB_ID,))
    bare_eff, bare_adj = m24(asg_config(front_door="none"), ())
    assert door_eff > bare_eff
    assert abs(door_adj - bare_adj) < Decimal("0.50"), (door_adj, bare_adj)


# --- I2: break-even on the effective basis, agreeing with the saving --------------------------


def signs_of(be: BreakEven | None) -> tuple[int, ...]:
    """The sign of d(k) = P50 present - P50 alternative at each ``K_GRID`` point of the
    break-even's own curve (+1: the alternative is cheaper there)."""
    if be is None:
        return ()
    return tuple((p.p50 > a.p50) - (p.p50 < a.p50) for _, p, a in be.curve)


def honest(be: BreakEven | None, saving: Range | None, signs: Sequence[int]) -> bool:
    """An oracle that shares no logic with ``_agreeing`` (#177 verify N2): it reads the curves
    at the grid points on each side of every crossing, not the crossings' own flags.

    1. Each reported crossing changes sign the way it says between the nearest non-zero grid
       points below and above it.
    2. Every sign change of the curves is reported, unless a veto stops the option there (a
       crossing dropped for disagreeing at k = 1 is a lost crossing).
    3. ``always_cheaper`` names the side the curves are on at every grid point.
    4. When the break-even claims a side (crossings or ``always_cheaper``), its side at k = 1
       is the saving's: ``always_cheaper``, and the curve at k = 1 (where the curves meet
       exactly at k = 1, the side just below or just above it).

    ``signs`` is ``signs_of`` the curve (empty: the curve wasn't kept; 1-3 are skipped)."""
    if be is None or not be.computed or saving is None or saving.p50 == 0:
        return True
    alt = saving.p50 > 0
    if be.always_cheaper is not None and (be.always_cheaper == "alt") != alt:
        return False
    if not signs:
        return True
    grid = list(zip(K_GRID, signs, strict=True))
    for c in be.crossings:
        below = [s for k, s in grid if k < c.k and s]
        above = [s for k, s in grid if k > c.k and s]
        if not below or not above:
            return False
        if (below[-1] > 0) == c.alt_cheaper_above or (above[0] > 0) != c.alt_cheaper_above:
            return False
    nonzero = [(k, s) for k, s in grid if s]
    for (k0, s0), (k1, s1) in itertools.pairwise(nonzero):
        if s0 == s1 or any(k0 <= c.k <= k1 for c in be.crossings):
            continue
        if not any(v.k_lo <= k1 and v.k_hi >= k0 for v in be.vetoed):
            return False
    if be.always_cheaper is not None:
        want = 1 if be.always_cheaper == "alt" else -1
        if any(s and s != want for s in signs):
            return False
    if not be.crossings and be.always_cheaper is None:
        return True
    one = K_GRID.index(1.0)
    if signs[one]:
        today = {signs[one] > 0}
    else:  # the curves meet at k = 1: either neighbouring side
        below = [s for s in signs[:one] if s]
        above = [s for s in signs[one + 1 :] if s]
        today = {s > 0 for s in (below[-1:] + above[:1])}
    return not today or alt in today


def side_agrees(e: OptionEval, signs: Sequence[int] | None = None) -> bool:
    """``honest`` for an evaluation; ``signs`` default to its break-even's curve."""
    return honest(e.break_even, e.saving, signs_of(e.break_even) if signs is None else signs)


def _probe(discount: int) -> list[OptionEval]:
    bill = {"effective_cost_usd": Decimal(500 - discount), "list_cost_usd": Decimal(500)}
    return [e for e in run(ctx(bill=bill)) if e.move_id in ("M24", "M25")]


def test_reviewer_probe_m25_dearer_is_not_always_alt() -> None:
    """The reviewer's probe: a $300 present discount makes M25 $183.60 dearer a month; the
    list curves said always_alt. On the effective basis it is never the alternative."""
    m25 = next(e for e in _probe(300) if e.move_id == "M25")
    assert m25.saving is not None and m25.saving.p50 < 0
    assert m25.break_even is not None and m25.break_even.state == "always_present"
    assert side_agrees(m25)


def test_reviewer_probe_m24_crossing_follows_the_discount() -> None:
    """The reviewer's probe: M24 crossed at 16.5 times today's traffic with the alternative
    cheaper below it, while the saving said dearer. Now the side agrees."""
    plain = next(e for e in _probe(0) if e.option_id == "ecs_fargate")
    dear = next(e for e in _probe(300) if e.option_id == "ecs_fargate")
    assert plain.break_even is not None and dear.break_even is not None
    assert [round(c.k, 1) for c in plain.break_even.crossings] == [16.5]
    assert dear.saving is not None and dear.saving.p50 < 0
    assert dear.break_even.state == "always_present"
    assert side_agrees(dear)


def test_alternative_curve_carries_its_commitment_change() -> None:
    """A carried plan covers $24 a month of Fargate (not of the ALB, #177 verify N1); with an
    $80 present discount the saving is just positive, and the effective curves cross above
    today's traffic (worked out, the alternative cheaper below the crossing). On list curves
    they would disagree at k = 1."""
    bill = {"effective_cost_usd": Decimal(420), "list_cost_usd": Decimal(500)}
    c = replace(ctx(bill=bill), held=(CARRIED,))
    got = run(c, days=_days("sp-c", "1", "1"), observed_share=Decimal("0.3"))
    e = by(got, "M24", "ecs_fargate", "x86_64")[0]
    assert e.saving is not None and e.saving.p50 > 0
    assert e.break_even is not None and e.break_even.state == "crossings"
    assert [(round(x.k), x.alt_cheaper_above) for x in e.break_even.crossings] == [(5, False)]


def test_disagreeing_break_even_claims_nothing() -> None:
    """The guard itself: an always_cheaper on the wrong side of today's traffic, or crossings
    whose nearest ones put today's traffic on the wrong side, claim nothing (not worked
    out, never ``computed`` with every crossing dropped)."""
    up, down = (
        Range(Decimal(1), Decimal(2), Decimal(3)),
        Range(Decimal(-3), Decimal(-2), Decimal(-1)),
    )
    always = BreakEven((), "alt", (), Decimal(0), (), True)
    assert _agreeing(always, up) == always
    assert _agreeing(always, down).state == "not_computed"
    # Not alternating (only a veto between them could do that): below 3 the alternative is
    # dearer, above 0.5 cheaper; today's traffic can't be on both sides.
    torn = BreakEven((Crossing(0.5, True), Crossing(3.0, True)), None, (), Decimal(0), (), True)
    for saving in (up, down):
        got = _agreeing(torn, saving)
        assert got.state == "not_computed" and got.crossings == ()


SAVING_UP = Range(Decimal(5), Decimal(10), Decimal(15))


def test_agreeing_keeps_every_crossing_when_the_nearest_agree() -> None:
    """#177 verify N2: crossings alternate, so only the nearest one on each side of k = 1
    says which option is cheaper today. Saving +10, cheaper below 2 and above 5: both kept."""
    be = BreakEven((Crossing(2.0, False), Crossing(5.0, True)), None, (), Decimal(1), (), True)
    assert _agreeing(be, SAVING_UP) == be
    # The converse: dearer today, cheaper from 2 to 5.
    down = Range(Decimal(-15), Decimal(-10), Decimal(-5))
    rev = BreakEven((Crossing(2.0, True), Crossing(5.0, False)), None, (), Decimal(-1), (), True)
    assert _agreeing(rev, down) == rev
    # Crossings on both sides of today's traffic: cheaper from 0.5 to 3.
    around = BreakEven((Crossing(0.5, True), Crossing(3.0, False)), None, (), Decimal(1), (), True)
    assert _agreeing(around, SAVING_UP) == around


def test_agreeing_drops_a_genuinely_disagreeing_set() -> None:
    """Dearer just above today's traffic (the nearest crossing, at 2, has the alternative
    cheaper above it) while the saving says cheaper: not worked out, nothing claimed."""
    be = BreakEven((Crossing(2.0, True), Crossing(5.0, False)), None, (), Decimal(0), (), True)
    got = _agreeing(be, SAVING_UP)
    assert got.state == "not_computed" and got.crossings == () and got.always_cheaper is None
    # The break-even's own side at k = 1 (margin_k1) disagrees: the same.
    off = replace(be, crossings=(Crossing(2.0, False),), margin_k1=Decimal("-0.01"))
    assert _agreeing(off, SAVING_UP).state == "not_computed"


def test_agreeing_reads_past_a_vetoed_stretch() -> None:
    """A crossing a veto stops isn't reported, so the nearest reported one beyond a vetoed
    stretch doesn't say the side today; the margin at k = 1 still does."""
    from cloudoptics.costmap.deploy.types import Stretch

    # True crossings 0.2 (up), 0.5 (down, vetoed), 3 (up): dearer today, cheaper above 3.
    be = BreakEven(
        (Crossing(0.2, True), Crossing(3.0, True)),
        None,
        (Stretch(0.45, 0.55, "V-X"),),
        Decimal("-0.05"),
        (),
        True,
        crossed=True,
    )
    down = Range(Decimal(-15), Decimal(-10), Decimal(-5))
    assert _agreeing(be, down) == be
    assert _agreeing(be, SAVING_UP).state == "not_computed"


def _synthetic(roots: Sequence[float], lead: float, veto: tuple[int, int] | None) -> BreakEven:
    """Break-even of a present whose cost minus the alternative's is ``lead`` x the product of
    (log k - root) over the roots (sign changes exactly there), through ``break_even``."""

    def d(k: float) -> float:
        return lead * math.prod(math.log(k) - r for r in roots)

    def cost_p(k: float) -> np.ndarray:
        return np.full(4, 100.0 + 50.0 * math.tanh(d(k)))  # a cost is never negative

    def cost_a(k: float) -> np.ndarray:
        return np.full(4, 100.0)

    def vetoed_at(k: float) -> tuple[str, ...]:
        if veto is None:
            return ()
        lo, hi = K_GRID[veto[0]], K_GRID[min(veto[0] + veto[1], len(K_GRID) - 1)]
        return ("V-X",) if lo <= k <= hi else ()

    return break_even(cost_p, cost_a, vetoed_at)


_LOGK = st.floats(min_value=math.log(0.06), max_value=math.log(18.0))
_SEEN: dict[str, int] = {}


@settings(max_examples=400, deadline=None, derandomize=True, database=None)
@given(
    roots=st.lists(_LOGK, max_size=4, unique=True),
    lead=st.sampled_from([-1.0, 1.0]),
    up=st.booleans(),
    veto=st.none() | st.tuples(st.integers(0, 40), st.integers(0, 8)),
)
@example(roots=[math.log(2.0), math.log(5.0)], lead=1.0, up=True, veto=None)
@example(roots=[math.log(2.0), math.log(5.0)], lead=-1.0, up=False, veto=None)
@example(roots=[math.log(0.5), math.log(3.0)], lead=-1.0, up=True, veto=None)
@example(roots=[math.log(0.3), math.log(1.5), math.log(6.0)], lead=1.0, up=False, veto=None)
def test_agreeing_matches_the_curves(
    roots: list[float], lead: float, up: bool, veto: tuple[int, int] | None
) -> None:
    """Property (#177 verify N2): on generated curves with up to four crossings, a vetoed
    stretch and either sign of saving, ``_agreeing`` leaves an honest break-even as it is
    (every crossing kept) unless the curves tie at k = 1, and what it returns is honest by
    the curves."""
    raw = _synthetic(roots, lead, veto)
    saving = SAVING_UP if up else Range(Decimal(-15), Decimal(-10), Decimal(-5))
    signs = signs_of(raw)
    got = _agreeing(raw, saving)
    assert honest(got, saving, signs), (raw.crossings, raw.vetoed, raw.margin_k1, up)
    if honest(raw, saving, signs) and signs[K_GRID.index(1.0)]:  # at a tie it may drop it
        assert got == raw, (raw.crossings, raw.vetoed, raw.margin_k1, up)
    if got.computed and len(got.crossings) >= 2:
        _SEEN["kept"] = _SEEN.get("kept", 0) + 1


def test_property_keeps_multi_crossing_sets() -> None:
    """The property is not vacuous: it keeps sets of two or more crossings."""
    _SEEN.clear()
    test_agreeing_matches_the_curves()
    assert _SEEN.get("kept", 0) >= 10, _SEEN


def test_break_even_agrees_with_saving_at_every_discount() -> None:
    for discount in (0, 60, 100, 300):
        for e in _probe(discount):
            assert side_agrees(e), (discount, e.option_id, e.saving, e.break_even)


def test_disagreeing_break_even_is_filtered_in_the_report(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The wiring: whatever break-even comes back, the evaluation never carries a side that
    disagrees with its saving."""
    from cloudoptics.costmap.deploy import replatform as rp

    def always_alt(present, p50, options, **_):  # type: ignore[no-untyped-def]
        return {o: BreakEven((), "alt", (), Decimal(0), (), True) for o in options}

    monkeypatch.setattr(rp, "break_even_options", always_alt)
    priced = [e for e in _probe(300) if e.saving is not None]
    assert priced
    for e in priced:
        assert e.saving is not None and e.saving.p50 < 0
        assert e.break_even is not None and e.break_even.state == "not_computed"


# --- I3: an unknown block veto is never recommended -------------------------------------------


def test_unknown_block_veto_is_couldnt_check_never_recommended() -> None:
    """M24 is detected; whether the app serves HTTP is unread, so V-NON-HTTP (block on
    unknown) can't be cleared for Express Mode: couldn't check, naming the veto, never
    recommended. Fargate, which that veto doesn't apply to, is still priced."""
    c = ctx(extra={"node.http_front_door": None})
    got = recommend(run(c), PASS, False, review_on=True)
    express = by(got, "M24", "ecs_express_mode", "x86_64")
    assert express
    for e in express:
        assert e.status == "couldnt_check", (e.status, e.reason_key)
        assert e.reason_key == "couldnt_check:V-NON-HTTP"
        assert any(h.veto_id == "V-NON-HTTP" and h.outcome == "unknown_block" for h in e.vetoes)
    assert any(e.saving is not None for e in by(got, "M24", "ecs_fargate"))


# --- I5: the front door comes from the node kinds ---------------------------------------------

REST_ID = "aws:111122223333:us-east-1:apigw_rest:api"
REST_REQ = {"usagetype": "USE1-ApiGatewayRequest"}


def _rest_rates():  # type: ignore[no-untyped-def]
    from deploy_helpers import card, ec2_rows, lambda_rows, row
    from test_deploy_replatform import ALB_HOURS, ALB_LCU, FARGATE_GB, FARGATE_VCPU, HTTP_API

    return card(
        *ec2_rows(),
        *lambda_rows(),
        row("AmazonECS", "SKU-FV", "0.04048", FARGATE_VCPU),
        row("AmazonECS", "SKU-FG", "0.004445", FARGATE_GB),
        row("AWSELB", "SKU-ALB", "0.0225", ALB_HOURS),
        row("AWSELB", "SKU-LCU", "0.008", ALB_LCU),
        row("AmazonApiGateway", "SKU-API", "0.000001", HTTP_API, unit="Requests"),
        row("AmazonApiGateway", "SKU-REST", "0.0000035", REST_REQ, unit="Requests"),
    )


def test_present_config_front_door_from_node_kinds() -> None:
    """An Auto Scaling group behind a REST API and no load balancer has a REST API door, not
    an ALB; with no front door node read there is no door to price."""
    from deploy_helpers import static, workload
    from test_deploy_simulate import CAT, fixture

    from cloudoptics.costmap.deploy.simulate import present_config
    from cloudoptics.costmap.deploy.types import Answers, OptionConfig
    from cloudoptics.costmap.model import ScalingRow
    from cloudoptics.costmap.profile.features import Features

    fx = fixture("asg_diurnal")
    rows = [
        ScalingRow("aws:111122223333:us-east-1:asg:web", r["source"], r["config"], r["coverage"])
        for r in fx["scaling"]
    ]
    w = workload(front=(REST_ID,))
    for kinds, want in (
        ({"apigw_rest"}, "apigw_rest"),
        ({"apigw_http"}, "apigw_http"),
        ({"alb"}, "alb"),
        ({"alb", "apigw_rest"}, "alb"),
        (set(), "none"),
    ):
        got = present_config(
            w, rows, "ok", static(**fx["static"]), Features(), Answers(), CAT, door_kinds=kinds
        )
        assert isinstance(got, OptionConfig)
        assert got.front_door == want, (kinds, got.front_door)


def _rest_ctx(door: str):  # type: ignore[no-untyped-def]
    from test_deploy_replatform import asg_config

    c = ctx(present=asg_config(front_door=door), front=(REST_ID,))
    return replace(c, rates=_rest_rates())


def test_rest_api_only_present_prices_its_api_and_no_alb() -> None:
    """The REST-API-only case: the present's door is its REST API (priced), no phantom ALB;
    M25 offers no load-balancer assembly; and the REST API stays in every M25 alternative,
    since we can't see whether anything else uses it."""
    from test_deploy_replatform import shared

    from cloudoptics.costmap.deploy import replatform as rp

    c = _rest_ctx("apigw_rest")
    present = rp._present(c, c.present, shared(c))
    assert isinstance(present, rp._Present)
    assert [leg.cfg.option_id for leg in present.door] == ["apigw_rest"]
    m25 = [e for e in run(c) if e.move_id == "M25"]
    assert "alb" not in {e.front_door for e in m25}
    # Behind an NLB (not simulated, so on neither side) the cheapest assembly is the function
    # URL with nothing else; behind a REST API the same assembly keeps paying for the API.
    rest = next(e for e in m25 if e.variant == "x86_64")
    plain = next(e for e in run(_rest_ctx("nlb")) if e.move_id == "M25" and e.variant == "x86_64")
    assert rest.front_door == plain.front_door == "lambda_function_url"
    assert rest.list_month_usd is not None and plain.list_month_usd is not None
    assert rest.list_month_usd > plain.list_month_usd


def test_http_api_present_reuses_its_api_for_m25() -> None:
    """Behind an HTTP API, the HTTP API assembly reuses that API (priced once); keeping the
    API and adding a function URL costs no less, so the API assembly is chosen."""
    e = next(
        e for e in run(_rest_ctx("apigw_http")) if e.move_id == "M25" and e.variant == "x86_64"
    )
    assert e.front_door == "apigw_http", e.front_door


# --- PR 7 I1: a kept tune saving is in the tuned present once (A7) ----------------------------


def test_kept_m17_lowers_replatform_saving_by_its_offset_per_draw() -> None:
    """A kept M17 (Spot) is an offset on the tuned present (``tune.TunedPresent``): every
    re-platform saving falls by exactly that offset, draw by draw, and break-even's present
    curve moves by the same amount, constant in k."""
    import numpy as np
    from test_deploy_replatform import shared

    from cloudoptics.costmap.deploy import replatform as rp
    from cloudoptics.costmap.deploy.tune import TunedPresent

    c = ctx()
    s = shared(c)
    n = int(np.asarray(s.b).shape[0])
    offset = np.full(n, 15.0)
    plain = evaluate(c, c.present, s)
    kept = evaluate(c, TunedPresent(c.present, offset, ("M17",)), s)
    a = by(plain, "M24", "ecs_fargate", "x86_64")[0]
    b = by(kept, "M24", "ecs_fargate", "x86_64")[0]
    job = rp._job(
        c, TunedPresent(c.present, np.linspace(10.0, 30.0, n), ("M17",)), PASS, s, TODAY, (), None
    )
    present = job.present
    assert isinstance(present, rp._Present)
    # Per draw: the tuned present's month is the configuration's minus each draw's offset.
    assert np.array_equal(rp._present_month_draws(present, job.offset), present.cost - job.offset)
    assert a.saving is not None and b.saving is not None
    for lo, hi in (
        (a.saving.p10, b.saving.p10),
        (a.saving.p50, b.saving.p50),
        (a.saving.p90, b.saving.p90),
    ):
        assert abs((lo - hi) - Decimal(15)) < Decimal("0.000002"), (lo, hi)
    assert a.break_even is not None and b.break_even is not None
    (_, pa, _), (_, pb, _) = a.break_even.curve[20], b.break_even.curve[20]
    (_, qa, _), (_, qb, _) = a.break_even.curve[30], b.break_even.curve[30]
    assert abs((pa.p50 - pb.p50) - (qa.p50 - qb.p50)) < Decimal("0.5")  # constant in k
    assert abs((pa.p50 - pb.p50) - Decimal(15)) < Decimal("0.000002")


def evaluate(c, tuned, s):  # type: ignore[no-untyped-def]
    from cloudoptics.costmap.deploy.replatform import evaluate_replatform

    return evaluate_replatform(c, tuned, PASS, s, today=TODAY)


# --- I1: round-trip caps from the platform workspace, read under the scheduler ----------------

FARGATE = ("M24", "ecs_fargate")
EXPRESS = ("M24", "ecs_express_mode")
LAMBDA = ("M25", "lambda_event")
MEDIUM = {FARGATE: "medium", EXPRESS: "medium", LAMBDA: "medium"}


def _tenant_with_connection(owner_sql) -> tuple[str, str]:  # type: ignore[no-untyped-def]
    import uuid

    tenant, conn = str(uuid.uuid4()), str(uuid.uuid4())
    owner_sql(
        "INSERT INTO tenant (id, name, country_code, display_currency) "
        "VALUES (%s, 'T', 'NG', 'NGN')",
        tenant,
    )
    # A version-2 marker (0x02), never decrypted here: a made-up legacy ciphertext is one the
    # re-encryption job can never upgrade, and test_reencrypt shares the database.
    owner_sql(
        "INSERT INTO cloud_connection (id, tenant_id, provider_account_id, account_type, "
        "role_arn, external_id_enc, stack_name) VALUES "
        "(%s, %s, '123456789012', 'standalone', 'arn', '\\x02', 's')",
        conn,
        tenant,
    )
    return tenant, conn


def _run(
    owner_sql, tenant: str, conn: str, days: int, results: str, kind: str = "roundtrip"
) -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at, options_version, "
        "results) VALUES (gen_random_uuid(), %s, %s, %s, now() - make_interval(days => %s), "
        "'v1', %s::jsonb)",
        tenant,
        conn,
        kind,
        days,
        results,
    )


def _result(pair: str, move: str, option: str, passed: str) -> str:
    body = {"schema": "roundtrip-1", "pair": pair, "move": move, "option": option}
    return json.dumps({**body, "variant": "arm64"})[:-1] + f', "passed": {passed}}}'


async def test_roundtrip_caps_come_from_the_platform_workspace(
    client, owner_sql, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """A run written to the platform workspace (A, which owns the staging connection) caps
    another workspace's (B's) report; B's own rows and the unset setting change nothing. A
    failed Fargate run caps Fargate and Express Mode at low; a pass lifts Fargate only."""
    from cloudoptics.costmap import deploy_jobs
    from cloudoptics.platform.settings import get_settings

    a, conn_a = _tenant_with_connection(owner_sql)
    b, conn_b = _tenant_with_connection(owner_sql)
    monkeypatch.setattr(get_settings(), "costmap_roundtrip_workspace", "")
    _run(owner_sql, a, conn_a, 3, _result("asg_to_fargate", "M24", "ecs_fargate", "false"))
    assert await deploy_jobs.roundtrip_caps() == MEDIUM  # unset: medium everywhere
    monkeypatch.setattr(get_settings(), "costmap_roundtrip_workspace", a)
    assert await deploy_jobs.roundtrip_caps() == {FARGATE: "low", EXPRESS: "low", LAMBDA: "medium"}
    _run(owner_sql, a, conn_a, 1, _result("asg_to_fargate", "M24", "ecs_fargate", "true"))
    _run(owner_sql, a, conn_a, 2, _result("asg_to_lambda", "M25", "lambda_event", "true"))
    _run(owner_sql, b, conn_b, 0, _result("asg_to_lambda", "M25", "lambda_event", "false"))
    assert await deploy_jobs.roundtrip_caps() == {FARGATE: None, EXPRESS: "medium", LAMBDA: None}
    for bad in (
        _result("asg_to_fargate", "M24", "ecs_fargate", '"yes"'),
        '{"schema": "roundtrip-0", "move": "M24", "option": "ecs_fargate", "passed": false}',
        "[1]",
    ):
        _run(owner_sql, a, conn_a, 0, bad)
        got = await deploy_jobs.roundtrip_caps()
        assert got[LAMBDA] is None
        assert got[FARGATE] in ("medium", None), bad  # never low from a malformed row
        owner_sql("DELETE FROM map_judge_run WHERE run_at > now() - interval '1 hour'")


async def test_roundtrip_caps_use_the_judges_reader_and_break_ties_to_the_fail(
    client, owner_sql, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """The report reads judge (a2)'s rows with ``roundtrip.translation_caps`` (#179): a pass and
    a fail of one pair at the same ``run_at`` cap at low whichever has the higher id (#179
    verify N6), and the row is read by its ``pair``."""
    from cloudoptics.costmap import deploy_jobs
    from cloudoptics.platform.settings import get_settings

    a, conn_a = _tenant_with_connection(owner_sql)
    monkeypatch.setattr(get_settings(), "costmap_roundtrip_workspace", a)
    at = "2027-01-15 09:00:00+00"
    for row_id, passed in (
        ("ffffffff-ffff-4fff-bfff-ffffffffffff", "true"),
        ("00000000-0000-4000-8000-000000000000", "false"),
    ):
        owner_sql(
            "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at, "
            "options_version, results) VALUES (%s, %s, %s, 'roundtrip', %s, 'v1', %s::jsonb)",
            row_id,
            a,
            conn_a,
            at,
            _result("asg_to_fargate", "M24", "ecs_fargate", passed),
        )
    try:
        assert await deploy_jobs.roundtrip_caps() == {
            FARGATE: "low",
            EXPRESS: "low",
            LAMBDA: "medium",
        }
    finally:
        owner_sql("DELETE FROM map_judge_run WHERE tenant_id = %s", a)
    assert not hasattr(deploy_jobs, "translation_caps")  # the interim reader is gone


async def test_roundtrip_policy_is_not_reachable_from_a_request_session(client, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """Only the scheduler sees another workspace's round-trip rows, and only those: a request
    session scoped to B sees none of A's rows, and the scheduler sees no other kind."""
    import uuid

    from sqlalchemy import text

    from cloudoptics.platform.db import get_sessionmaker, scheduler_scope, scope

    a, conn_a = _tenant_with_connection(owner_sql)
    b, _ = _tenant_with_connection(owner_sql)
    _run(owner_sql, a, conn_a, 1, _result("asg_to_fargate", "M24", "ecs_fargate", "true"))
    _run(owner_sql, a, conn_a, 1, "{}", kind="present")
    count = text("SELECT kind FROM map_judge_run WHERE tenant_id = :a")
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(b))
        assert (await db.execute(count, {"a": a})).all() == []
    async with get_sessionmaker()() as db, db.begin():
        await scheduler_scope(db)
        assert [r.kind for r in await db.execute(count, {"a": a})] == ["roundtrip"]


# --- I4: DC9 caps the DynamoDB moves ----------------------------------------------------------


def test_dc9_caps_dynamodb_moves_at_medium() -> None:
    """DC9 is not confirmed, so M35 and M36 never go above medium even when everything else
    is strong; the same strong case without DC9 (M24) reaches high. Their YAML carries the cap
    too; the code's DC9 cap holds on its own (the moves without their YAML rule)."""
    from test_deploy_replatform import MOVES, shared

    from cloudoptics.costmap.deploy import replatform as rp

    c = ctx(features={"history_days": 60})
    no_cap = {k: None for k in c.roundtrip_caps}
    c = replace(c, roundtrip_caps=no_cap)
    job = rp._job(c, c.present, PASS, shared(c), TODAY, (), None)
    strong = rp._confidence(job, MOVES.moves["M24"], "ecs_fargate", (), job.facts, None)
    assert strong == "high"
    for move_id, option_id in (("M35", "dynamodb_provisioned"), ("M36", "dynamodb_on_demand")):
        move = MOVES.moves[move_id]
        assert any(r.cap == "medium" and r.when == "True" for r in move.confidence_rules)
        bare = move.model_copy(update={"confidence_rules": []})
        got = rp._confidence(job, bare, option_id, (), job.facts, None)
        assert got == "medium", (move_id, got)


# --- minor 5: Fargate's 32 vCPU sizes ---------------------------------------------------------


def test_fargate_32_vcpu_sizes_are_modelled() -> None:
    """fargate-tasks-services.html (read 22 Dec 2026): 32 vCPU with 60, 120 or 244 GB. A
    server with 200 GB of memory fits the 244 GB task; above 244 GB nothing does, and the
    reason names that limit."""
    from cloudoptics.costmap.deploy import replatform as rp
    from cloudoptics.costmap.deploy.types import UnitSize
    from cloudoptics.costmap.report.copy import REPLATFORM_COULDNT_CHECK

    big = {(u.vcpu, u.memory_gib) for u in rp.FARGATE_SIZES if u.vcpu == 32.0}
    assert big == {(32.0, 60.0), (32.0, 120.0), (32.0, 244.0)}
    from test_deploy_replatform import asg_config

    c = ctx()
    fits = rp._task_alt(c, asg_config(unit=UnitSize(32.0, 200.0, "x")), "ecs_fargate", "x86_64")
    assert not isinstance(fits, rp.CouldntCheck) and fits.unit is not None
    assert (fits.unit.vcpu, fits.unit.memory_gib) == (32.0, 244.0)
    over = rp._task_alt(c, asg_config(unit=UnitSize(48.0, 384.0, "x")), "ecs_fargate", "x86_64")
    assert isinstance(over, rp.CouldntCheck) and over.reason_key == "task_too_large"
    assert "244 GB" in REPLATFORM_COULDNT_CHECK["task_too_large"]


# --- minor 1: the ALB that may go away --------------------------------------------------------


def test_kept_alb_says_its_cost_may_go_away() -> None:
    """While we can't see whether anything else uses the load balancer, M25 keeps its cost and
    says so before you move; when it is known (either way) the line isn't there."""
    from cloudoptics.costmap.report.copy import ALB_MAY_GO

    big = {"bytes_per_req_avg": 2 * 1024 * 1024}  # over 1 MB: the ALB-to-Lambda door is out
    for sole, shown in ((None, True), (False, False)):
        got = run(ctx(features=big, extra={"node.alb_sole_user": sole}))
        m25 = next(e for e in got if e.move_id == "M25" and e.variant == "x86_64")
        assert m25.front_door != "alb" and m25.saving is not None, m25
        assert (ALB_MAY_GO in m25.before_you_move) is shown, (sole, m25.before_you_move)


# --- minor 2: M25's function and door vetoes, together ----------------------------------------


def _m25_x86(c):  # type: ignore[no-untyped-def]
    return next(e for e in run(c) if e.move_id == "M25" and e.variant == "x86_64")


def test_m25_picks_the_cheapest_assembly_on_effective_cost(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """#177 verify N4: the assembly chosen is the one with the lowest effective cost, the
    basis of the saving shown, not the lowest list cost. With the ALB's only user, the
    function URL is cheapest at list; an effective cost $100 lower for the HTTP API (more
    than the list gap) makes it the one chosen."""
    from cloudoptics.costmap.deploy import replatform as rp

    c = ctx(extra={"node.alb_sole_user": True})
    plain = _m25_x86(c)
    assert plain.front_door == "lambda_function_url"
    real = rp._effective

    def cheaper_api(job, option_id, variant, list_p50, legs, door_legs):  # type: ignore[no-untyped-def]
        got = real(job, option_id, variant, list_p50, legs, door_legs)
        if any(d.cfg.option_id == "apigw_http" for d in door_legs):
            return replace(got, month_usd=got.month_usd - Decimal(100))
        return got

    monkeypatch.setattr(rp, "_effective", cheaper_api)
    got = _m25_x86(c)
    assert got.front_door == "apigw_http", got.front_door
    assert got.list_month_usd is not None and plain.list_month_usd is not None
    assert got.list_month_usd > plain.list_month_usd  # dearer at list, cheaper effective
    assert got.saving is not None and plain.saving is not None
    assert got.saving.p50 > plain.saving.p50


def test_m25_function_and_door_hits_counted_once() -> None:
    """V-LONG-CONN applies to the function and to its door: unknown connection lifetimes are
    one caveat, not two, so they don't compound to low on their own."""
    from test_deploy_replatform import asg_config

    c = ctx(
        present=asg_config(front_door="apigw_http"),
        front=(REST_ID,),
        features={"conn_lifetime_est_s": None},
    )
    e = _m25_x86(replace(c, rates=_rest_rates()))
    assert e.front_door == "apigw_http", e.front_door
    ids = [h.veto_id for h in e.vetoes]
    assert "V-LONG-CONN" in ids
    assert len(ids) == len(set(ids)), ids
    assert confidence_cap(e.vetoes) == "medium"


def test_m25_door_caveat_stretch_is_said_before_you_move(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A caveat that only the door has, above today's traffic, still reaches "before you move"
    as "at more than N times today's traffic"."""
    from cloudoptics.costmap.deploy import replatform as rp
    from cloudoptics.costmap.deploy import vetoes as veto_engine
    from cloudoptics.costmap.deploy.vetoes import VetoHit
    from cloudoptics.costmap.report.copy import AT_MORE_TRAFFIC

    real = veto_engine.hits_at
    line = "Check the door's request quota before you move."

    def hits_at(option_id, variant, octx, cat):  # type: ignore[no-untyped-def]
        found = real(option_id, variant, octx, cat)
        if option_id not in ("apigw_http", "lambda_function_url", "alb"):
            return found
        extra = VetoHit("V-TEST-DOOR", "caveat", "x", line, (), False)

        def at(k: float):  # type: ignore[no-untyped-def]
            return (*found(k), extra) if k > 2.0 else found(k)

        return at

    monkeypatch.setattr(rp.veto_engine, "hits_at", hits_at)
    e = _m25_x86(ctx(extra={"node.alb_sole_user": True}))
    assert e.front_door is not None and e.saving is not None
    # The last grid point where it is clear, below 2: "at more than 1.8 times".
    want = AT_MORE_TRAFFIC.format(k="1.8", line=line)
    assert want in e.before_you_move, e.before_you_move


def test_m25_function_rules_read_the_function_context(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The function's confidence rules read the function's own facts: its provisioned
    concurrency is set in the function's context (``_option_ctx``), not the door's."""
    from cloudoptics.costmap.deploy import replatform as rp

    seen: list[dict[str, object]] = []
    real = rp._confidence

    def spy(job, move, option_id, hits, facts, eff):  # type: ignore[no-untyped-def]
        if move.id == "M25":
            seen.append(dict(facts))
        return real(job, move, option_id, hits, facts, eff)

    monkeypatch.setattr(rp, "_confidence", spy)
    _m25_x86(ctx(extra={"node.alb_sole_user": True}))
    assert seen
    assert all(f.get("workload.provisioned_concurrency") is not None for f in seen), seen[0]


# --- break-even curves in 730-hour months (ADR-024 §4.5; the shifts are 730-hour) --------------


def test_curve_at_today_is_the_730_hour_month_the_saving_uses() -> None:
    """The break-even curves add 730-hour shifts (the present's bill discount, the kept tune
    moves' offset, the alternative's commitment change) to simulated costs, so each curve is
    a 730-hour month too: at k = 1 it is exactly the cost the saving reads (``_cost``)."""
    from test_deploy_replatform import shared

    from cloudoptics.costmap.deploy.replatform import _curve, _job, _Present
    from cloudoptics.costmap.deploy.simulate import HOURS_PER_MONTH

    c = ctx()
    s = shared(c)
    job = _job(c, c.present, PASS, s, TODAY, (), None)
    present = job.present
    assert isinstance(present, _Present)
    curve = _curve(job.ctx, present.legs, s)
    assert np.allclose(curve(1.0), present.cost, rtol=1e-12, atol=0)
    hours = np.asarray(s.months).shape[1]
    assert hours == 720 and HOURS_PER_MONTH == 730.0
    # Every part is scaled, not the sum once: two legs scale the same as one.
    parts = [_curve(job.ctx, [leg], s)(1.0) for leg in present.legs]
    assert np.allclose(sum(parts), curve(1.0), rtol=1e-12, atol=0)


def test_break_even_k_is_unchanged_by_a_consistent_month_scale() -> None:
    """Scaling both curves and their constant shifts by 730/720 moves no crossing: break-even
    is where the curves' difference changes sign. Mixing the units (curves at 720 hours,
    shifts at 730) moves it; that was the bug."""
    present = np.linspace(80.0, 120.0, 64)
    alt = present * 0.6

    def crossings(curve_scale: float, shift_scale: float) -> list[float]:
        def p(k: float) -> np.ndarray:
            return present * k * curve_scale + 10.0 * shift_scale

        def a(k: float) -> np.ndarray:
            return alt * k * curve_scale + 50.0 * shift_scale

        be = break_even(p, a, lambda k: ())
        return [round(x.k, 4) for x in be.crossings]

    month = 730 / 720
    base = crossings(1.0, 1.0)
    assert base  # the curves cross once, near k = 1
    assert crossings(month, month) == base
    assert crossings(1.0, month) != base
