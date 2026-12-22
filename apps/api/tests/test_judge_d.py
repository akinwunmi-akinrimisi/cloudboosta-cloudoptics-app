"""Judge (d): no recommendation breaks a veto (plan Task 24, ADR-024 §10; S49).

Property tests over generated workloads (``strategies_deploy``): 10,000 derandomised examples
in CI (``HYPOTHESIS_PROFILE=judge_d``, conftest), 500 locally.

**One plan per example.** Every property is the same ``@given`` function wrapped around its
own check, so under ``derandomize`` the six tests draw the same examples; the plan of an example
is worked out once (``_PLANS``, break-even curves dropped to keep memory small) and each test
checks it. ``test_plan_is_deterministic`` works the plan out again and compares.

**Task 19 stand-in.** The plan feeds the T-present from Task 19's ``evaluate_tune`` and
``tuned_present``, which another PR builds. Until they land the generated present stands in for
the T-present (``evaluate_replatform`` takes it as ``tuned``); swapping in
``tuned_present(ctx, evaluate_tune(ctx, shared))`` is a one-line change in ``_fresh``.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from hypothesis import HealthCheck, given, settings
from strategies_deploy import CAT, MOVES, TODAY, VETO_KEYS, Case, cases
from test_deploy_replatform_review import side_agrees, signs_of

from cloudoptics.costmap.deploy import vetoes as engine
from cloudoptics.costmap.deploy.rank import recommend
from cloudoptics.costmap.deploy.replatform import (
    REPLATFORM_MOVES,
    OptionEval,
    evaluate_replatform,
    judged_contexts,
)
from cloudoptics.costmap.deploy.types import K_GRID
from cloudoptics.costmap.deploy.vetoes import confidence_cap, vetoes_at
from cloudoptics.costmap.options.expr import compile_expr, fact_specs

#: Locally 500 examples (``JUDGE_D_EXAMPLES`` overrides); CI's ``judge_d`` profile runs 10,000.
LOCAL = settings(
    max_examples=int(os.environ.get("JUDGE_D_EXAMPLES", "500")),
    deadline=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
CI = os.environ.get("HYPOTHESIS_PROFILE") == "judge_d"
_ORDER = {"low": 0, "medium": 1, "high": 2}
_BLOCKING = ("blocked", "unknown_block")
_PLANS: dict[tuple[Any, ...], list[OptionEval]] = {}
_SIGNS: dict[tuple[Any, ...], list[tuple[int, ...]]] = {}


def _full(case: Case) -> list[OptionEval]:
    """The workload's re-platform options, ranked as the report ranks them, curves kept."""
    evals = evaluate_replatform(
        case.ctx,
        case.tuned,
        case.gate,
        case.shared,
        today=TODAY,
        deadline=float("inf"),
        days=case.days,
        observed_share=case.observed_share,
    )
    return recommend(evals, case.gate, case.ctx.day_rate_usd is not None, review_on=True)


def _dropped(evals: list[OptionEval]) -> list[OptionEval]:
    return [
        replace(e, break_even=replace(e.break_even, curve=())) if e.break_even is not None else e
        for e in evals
    ]


def _fresh(case: Case) -> list[OptionEval]:
    """``_full`` with the break-even curves dropped (what ``plan`` keeps)."""
    return _dropped(_full(case))


def plan(case: Case) -> list[OptionEval]:
    """The plan, and in ``_SIGNS`` the sign of each option's curve difference on the grid
    (small, unlike the curves; the break-even oracle reads it)."""
    got = _PLANS.get(case.key)
    if got is None:
        full = _full(case)
        _SIGNS[case.key] = [signs_of(e.break_even) for e in full]
        got = _PLANS[case.key] = _dropped(full)
    return got


def _property(check: Callable[[Case, list[OptionEval]], None], *, ci_cap: int | None = None) -> Any:
    """``ci_cap`` limits a check that re-plans every case (it cannot use the shared plans) so
    CI's 10,000-example run stays inside the job's time limit; derandomised, its examples are
    the first ``ci_cap`` of the same sequence the other checks see."""

    @given(cases())
    def run(case: Case) -> None:
        check(case, plan(case))

    run.__doc__ = check.__doc__
    if not CI:
        return LOCAL(run)
    return settings(max_examples=ci_cap)(run) if ci_cap is not None else run


def _blocking_veto(case: Case, evals: list[OptionEval]) -> None:
    """At k = 1 and at every reported crossing, a recommended option (and its M25 front door)
    has no ``blocked`` or ``unknown_block`` hit. A crossing is never inside a stretch where a
    veto blocks the option, and those stretches are where the engine blocks it on the grid."""
    for e in evals:
        if e.status != "recommended":
            continue
        assert not any(h.outcome in _BLOCKING for h in e.vetoes)
        crossings = e.break_even.crossings if e.break_even is not None else ()
        contexts = judged_contexts(case.ctx, case.tuned, case.shared, e)
        for k in sorted({1.0, *(c.k for c in crossings)}):
            for option_id, variant, octx in contexts:
                hits = vetoes_at(option_id, variant, octx.facts(k), CAT)
                assert not any(h.outcome in _BLOCKING for h in hits), (option_id, k, hits)
        if e.break_even is not None and e.break_even.computed:
            k = case.k
            stretch = any(s.k_lo <= k <= s.k_hi for s in e.break_even.vetoed)
            engine = any(
                h.outcome in _BLOCKING
                for option_id, variant, octx in contexts
                for h in vetoes_at(option_id, variant, octx.facts(k), CAT)
            )
            assert stretch == engine, (k, e.break_even.vetoed)
            assert k in K_GRID


def _closed_option(case: Case, evals: list[OptionEval]) -> None:
    """Every option is a target option; none closed to new customers is recommended."""
    for e in evals:
        option = CAT.options[e.option_id]
        assert "target" in option.role, e.option_id
        if e.status == "recommended":
            assert option.status != "closed_to_new_customers", e.option_id


def _lambda_timeout(case: Case, evals: list[OptionEval]) -> None:
    """V-LAMBDA-TIMEOUT: a Lambda target is never recommended when a request can take longer
    than 1,800 seconds, or when how long requests take is unknown."""
    longest = case.ctx.features.latency_max_s
    for e in evals:
        if e.option_id == "lambda_event" and e.status == "recommended":
            assert longest is not None and longest <= 1800


def _deterministic(case: Case, evals: list[OptionEval]) -> None:
    """The same inputs twice give byte-equal evaluations."""
    assert repr(_fresh(case)) == repr(evals)


def _never_safe(case: Case, evals: list[OptionEval]) -> None:
    """No re-platform move is safe without answers, so none is recommended while an answer it
    requires is unanswered."""
    facts = case.ctx.facts()
    for move_id in REPLATFORM_MOVES:
        assert MOVES.moves[move_id].safe_without_answers == "no"
    for e in evals:
        if e.status != "recommended" or e.move_id is None:
            continue
        for req in MOVES.moves[e.move_id].requires:
            if req.startswith("answers."):
                assert facts.get(req) is not None, (e.move_id, req)


def _caveat_cap(case: Case, evals: list[OptionEval]) -> None:
    """X20a: every option's confidence is at most ``vetoes.confidence_cap`` of its own hits
    (three quota caveats: medium at most; a quota caveat and any other caveat: low, never
    recommended)."""
    for e in evals:
        cap = confidence_cap(e.vetoes)
        if e.confidence is not None and cap is not None:
            assert _ORDER[e.confidence] <= _ORDER[cap], (e.confidence, cap, e.vetoes)
        if cap == "low":
            assert e.status != "recommended"


def _break_even_side(case: Case, evals: list[OptionEval]) -> None:
    """#177 review I2, verify N2: break-even is on the effective basis, so no reported side
    disagrees with the saving's sign at today's traffic, and by the curves' own signs every
    crossing is where and which way it says and none is lost (``side_agrees``)."""
    for e, signs in zip(evals, _SIGNS[case.key], strict=True):
        assert side_agrees(e, signs), (e.option_id, e.saving, e.break_even, signs)


test_no_recommended_option_has_a_blocking_veto = _property(_blocking_veto)
test_break_even_agrees_with_the_saving = _property(_break_even_side)
test_no_closed_option_is_a_target = _property(_closed_option)
test_no_lambda_target_above_1800_seconds = _property(_lambda_timeout)
test_plan_is_deterministic = _property(_deterministic, ci_cap=1_000)
test_replatform_never_marked_safe = _property(_never_safe)
test_confidence_never_above_the_caveat_cap = _property(_caveat_cap)


def test_examples_reach_decisions() -> None:
    """The strategies are not vacuous: across a fixed sample, options are recommended, listed,
    blocked and couldn't be checked or priced."""
    seen: dict[str, int] = {}
    moves: set[str] = set()

    @settings(
        max_examples=150,
        deadline=None,
        derandomize=True,
        database=None,
        suppress_health_check=list(HealthCheck),
    )
    @given(cases())
    def sample(case: Case) -> None:
        for e in plan(case):
            seen[e.status] = seen.get(e.status, 0) + 1
            moves.add(e.move_id or "")

    sample()
    assert set(seen) >= {"recommended", "listed", "blocked", "couldnt_check", "couldnt_price"}
    # #177 review I4: every re-platform move is evaluated in the sample.
    assert set(REPLATFORM_MOVES) <= moves, sorted(set(REPLATFORM_MOVES) - moves)


def test_veto_keys_are_read_by_no_detect() -> None:
    """#177 review I3: the strategy's veto-only fields are read by vetoes and by no
    re-platform ``detect``, so perturbing them leaves detection alone."""
    specs = frozenset(fact_specs())
    detect: set[str] = set()
    for move_id in REPLATFORM_MOVES:
        detect |= set(compile_expr(MOVES.moves[move_id].detect, specs).names)
    prefix = {"f": "profile.", "s": "node.", "a": "answers.", "x": ""}
    for key in VETO_KEYS:
        head, _, name = key.partition(".")
        assert f"{prefix[head]}{name}" not in detect, key


def digest(n: int) -> str:
    """A digest of the first ``n`` derandomised examples' plans (``_fresh``)."""
    import hashlib

    h = hashlib.sha256()

    @settings(
        max_examples=n,
        deadline=None,
        derandomize=True,
        database=None,
        suppress_health_check=list(HealthCheck),
    )
    @given(cases())
    def sample(case: Case) -> None:
        h.update(repr(_fresh(case)).encode("utf-8"))

    sample()
    return h.hexdigest()


def test_plans_do_not_depend_on_the_hash_seed() -> None:
    """#177 review minor 9: the same examples give byte-equal plans under two other
    ``PYTHONHASHSEED`` values (no set or dict order leaks into a plan)."""
    import subprocess
    import sys
    from pathlib import Path

    here = Path(__file__).parent
    code = (
        f"import sys; sys.path.insert(0, {str(here)!r}); "
        "from test_judge_d import digest; print(digest(25))"
    )
    got = set()
    for seed in ("1", "2"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        env.pop("HYPOTHESIS_PROFILE", None)
        # our own interpreter running a fixed script, no outside input
        argv = [sys.executable, "-c", code]
        out = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=600)  # noqa: S603
        assert out.returncode == 0, "the subprocess failed"  # never print its output (S49)
        got.add(out.stdout.strip().splitlines()[-1])
    assert len(got) == 1 and len(next(iter(got))) == 64
    assert next(iter(got)) == digest(25)


@settings(max_examples=60, deadline=None, derandomize=True, database=None)
@given(cases())
def test_memoised_hits_match_the_plain_path(case: Case) -> None:
    """#177 review minor 11: on generated cases, every option and variant gives the same
    answers through one shared ``hits_at`` memo (asked out of order, as replatform does) as
    through the plain path that works the facts out afresh at each k."""
    ctx = case.ctx
    for option_id in sorted(CAT.options):
        for variant in list(CAT.options[option_id].variants) or [""]:
            memo = engine.hits_at(option_id, variant, ctx, CAT)
            for k in reversed(K_GRID):
                assert tuple(memo(k)) == vetoes_at(option_id, variant, ctx.facts(k), CAT)
            args = (option_id, variant, ctx, CAT)
            assert engine.stretches(*args, hits=memo) == engine.stretches(*args)
            assert engine.caveat_stretches(*args, hits=memo) == engine.caveat_stretches(*args)
            with_memo = engine.vetoed_at(*args, hits=memo)
            plain = engine.vetoed_at(*args)
            assert [with_memo(k) for k in K_GRID] == [plain(k) for k in K_GRID]
