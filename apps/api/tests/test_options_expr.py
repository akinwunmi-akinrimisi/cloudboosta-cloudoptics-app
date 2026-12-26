"""The catalogue expression language (ADR-024 §3.1, plan Task 9, S5b.3).

A whitelisted subset of Python expressions, parsed with ``ast.parse(mode="eval")`` and run by
our own evaluator (never ``eval``/``exec``). A fact we couldn't check is ``UNKNOWN``, and
``and``/``or``/``not`` follow Kleene's strong three-valued logic.
"""

from __future__ import annotations

import itertools
import math
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cloudoptics.costmap.options.expr import (
    UNKNOWN,
    ExprError,
    compile_expr,
    load_facts,
)

DECLARED = frozenset({"a", "b", "c", "profile.x", "profile.y", "node.platform", "k"})


def run(src: str, **facts: Any) -> object:
    return compile_expr(src, DECLARED).eval(facts)


# --- Kleene ------------------------------------------------------------------------------------

T, F, U = True, False, UNKNOWN
# Kleene K3 (strong): AND is the minimum and OR the maximum over F < U < T.
AND = {
    (T, T): T, (T, U): U, (T, F): F,
    (U, T): U, (U, U): U, (U, F): F,
    (F, T): F, (F, U): F, (F, F): F,
}  # fmt: skip
OR = {
    (T, T): T, (T, U): T, (T, F): T,
    (U, T): T, (U, U): U, (U, F): U,
    (F, T): T, (F, U): U, (F, F): F,
}  # fmt: skip


def _fact(v: object) -> object:
    return None if v is UNKNOWN else v


def test_kleene_truth_tables() -> None:
    for (x, y), want in AND.items():
        assert run("a and b", a=_fact(x), b=_fact(y)) is want, (x, y)
    for (x, y), want in OR.items():
        assert run("a or b", a=_fact(x), b=_fact(y)) is want, (x, y)
    assert run("not a", a=True) is False
    assert run("not a", a=False) is True
    assert run("not a") is UNKNOWN
    # Three operands fold the same way.
    assert run("a and b and c", a=True, b=None, c=False) is False
    assert run("a or b or c", a=False, b=None, c=True) is True


def test_unknown_is_not_a_bool() -> None:
    with pytest.raises(TypeError):
        bool(UNKNOWN)
    assert repr(UNKNOWN) == "UNKNOWN"


def test_unknown_propagates_through_arithmetic_and_compare() -> None:
    assert run("a + 1") is UNKNOWN
    assert run("a * b", a=2) is UNKNOWN
    assert run("-a") is UNKNOWN
    assert run("a > 3") is UNKNOWN
    assert run("a == 'linux'") is UNKNOWN
    assert run("a in ('x', 'y')") is UNKNOWN
    assert run("min(a, 3)") is UNKNOWN
    assert run("ceil(a)") is UNKNOWN
    # Known values compute.
    assert run("a + b * 2", a=1, b=3) == 7
    assert run("a / b", a=3, b=2) == 1.5
    assert run("a / b", a=3, b=0) is UNKNOWN  # no division error at eval time
    assert run("a <= b < c", a=1, b=2, c=3) is True
    assert run("a <= b < c", a=1, b=None, c=0) is UNKNOWN  # both links touch the unknown
    assert run("a <= c < b", a=1, b=None, c=0) is False  # one false link settles the chain
    assert run("a not in ('x', 'y')", a="z") is True
    # A comparison that is false anyway stays false even with an unknown elsewhere.
    assert run("a > 3 and b", a=1) is False


def test_dotted_names_and_missing_facts() -> None:
    assert run("profile.x >= 0.5", **{"profile.x": 0.7}) is True
    assert run("profile.x >= 0.5") is UNKNOWN
    assert run("node.platform == 'linux'", **{"node.platform": "linux"}) is True


@pytest.mark.parametrize(
    "src",
    [
        "__import__('os')",
        "a.__class__",
        "open('x')",
        "(lambda: 1)()",
        "[x for x in (1, 2)]",
        "f'{a}'",
        "a[0]",
        "a if b else c",
        "a ** 2",
        "a // 2",
        "a % 2",
        "a is None",
        "min(a, key=b)",
        "{1: 2}",
        "{1, 2}",
        "(a := 1)",
        "None",
        "b'x'",
        "a.b.c",
        "ceil(a, b)",
        "min(a)",
        "~a",
        "a & b",
        "*a",
    ],
)
def test_rejects_unsafe_syntax(src: str) -> None:
    with pytest.raises(ExprError):
        compile_expr(src, DECLARED)


def test_rejects_statements_and_garbage() -> None:
    for src in ("import os", "a = 1", "", "a +", "1; 2"):
        with pytest.raises(ExprError):
            compile_expr(src, DECLARED)


def test_rejects_oversized_or_deep_input() -> None:
    # ast.parse can exhaust the C stack on very deep input (Python ast docs): refused first.
    with pytest.raises(ExprError):
        compile_expr("(" * 200 + "a" + ")" * 200, DECLARED)
    with pytest.raises(ExprError):
        compile_expr(" or ".join(["a"] * 2000), DECLARED)


def test_undeclared_name_rejected() -> None:
    with pytest.raises(ExprError, match=r"profile\.z"):
        compile_expr("profile.z > 1", DECLARED)
    with pytest.raises(ExprError, match="nope"):
        compile_expr("nope", DECLARED)
    # A declared prefix alone is not a name.
    with pytest.raises(ExprError):
        compile_expr("profile > 1", DECLARED)


def test_min_max_ceil_allowed() -> None:
    assert run("min(a, b, 10)", a=4, b=7) == 4
    assert run("max(a, 2)", a=1) == 2
    assert run("ceil(a / 3)", a=10) == 4
    assert run("ceil(a)", a=float("inf")) is UNKNOWN
    assert run("ceil(a)", a=float("nan")) is UNKNOWN


def test_names_recorded() -> None:
    expr = compile_expr("profile.x > 1 and (a or node.platform == 'linux')", DECLARED)
    assert expr.names == frozenset({"profile.x", "a", "node.platform"})
    assert expr.literals == frozenset({("node.platform", "linux")})


def test_type_mismatch_is_unknown_not_an_error() -> None:
    assert run("a + 1", a="text") is UNKNOWN
    assert run("a < 1", a="text") is UNKNOWN
    assert run("a + 1", a=True) is UNKNOWN  # a bool is not a number here
    assert run("a in (1, 2)", a="text") is False  # a str is never equal to a number


# --- totality and determinism (Hypothesis) -----------------------------------------------------

NAMES = sorted(DECLARED)
values = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(10**6), max_value=10**6),
    st.floats(allow_nan=True, allow_infinity=True),
    st.sampled_from(["linux", "windows", "", "x"]),
)
leaf = st.one_of(
    st.sampled_from(NAMES),
    st.integers(min_value=-1000, max_value=1000).map(str),
    st.floats(min_value=-1e6, max_value=1e6, allow_nan=False).map(repr),
    st.sampled_from(["'linux'", "True", "False", "('a', 'b')", "[1, 2]"]),
)


def _combine(children: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
    binop = st.sampled_from(["+", "-", "*", "/", "<", "<=", ">", ">=", "==", "!=", "and", "or"])
    return st.one_of(
        st.tuples(children, binop, children).map(lambda t: f"({t[0]} {t[1]} {t[2]})"),
        children.map(lambda c: f"(not {c})"),
        children.map(lambda c: f"(-{c})"),
        st.tuples(children, children).map(lambda t: f"min({t[0]}, {t[1]})"),
        st.tuples(children, children).map(lambda t: f"max({t[0]}, {t[1]})"),
        children.map(lambda c: f"ceil({c})"),
        children.map(lambda c: f"({c} in ('linux', 1, 2.5))"),
        children.map(lambda c: f"({c} not in [0, 'x'])"),
    )


trees = st.recursive(leaf, _combine, max_leaves=12)


def _key(v: object) -> str:
    if isinstance(v, float) and math.isnan(v):
        return "nan"
    return repr(v)


@settings(max_examples=400, suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(src=trees, facts=st.dictionaries(st.sampled_from(NAMES), values))
def test_eval_is_total_and_deterministic(src: str, facts: dict[str, object]) -> None:
    expr = compile_expr(src, DECLARED)
    first = expr.eval(facts)
    second = compile_expr(src, DECLARED).eval(dict(reversed(list(facts.items()))))
    assert _key(first) == _key(second)
    assert first is UNKNOWN or isinstance(first, (bool, int, float, str, tuple))


# --- the ADR's predicates compile against facts.yaml ---------------------------------------------

# ADR-024 §5 (detect rules written as predicates), §6.1 (the M24-M36 detect column) and §6.3 (the
# veto `when` column), with the ADR's bare names written as declared dotted names (plan Task 9).
ADR_PREDICATES = [
    # §6.1
    "node.platform == 'linux' and not node.gpu_family and (profile.cpu_p95 <= 40 or "
    "profile.floor_util <= 0.5) and workload.units_mean <= 20",
    "(profile.zero_hour_share >= 0.3 or profile.busy_share <= 0.1) and "
    "profile.latency_max_s <= 1800 and node.platform == 'linux' and not node.gpu_family",
    "profile.busy_share >= 0.5 and profile.zero_hour_share <= 0.05 and "
    "profile.quiet_hour_share <= 0.1",
    "profile.busy_share >= 0.5 and profile.zero_hour_share <= 0.05 and "
    "profile.quiet_hour_share <= 0.1 and bill.lambda_compute_cost_share >= 0.5",
    "profile.busy_share >= 0.6 and workload.service_vcpu_mean >= 16 and node.platform == 'linux'",
    "workload.cluster_cpu_p95 <= 30 and workload.task_size_known",
    "workload.kind == 'apprunner_svc' and bill.bill_cost > 0",
    "(bill.s3_internet_egress_cost > 0 and not bill.cloudfront_in_app) or "
    "(bill.amplify_data_served_cost > 0 and bill.amplify_ssr_usage == 0)",
    "profile.ddb_steady_hour_share >= 0.9",
    "workload.provisioned_util_mean <= 0.3 or profile.ddb_throttled_hour_share >= 0.05",
    # §5
    "profile.peak_to_mean_h >= 1.5",
    "profile.diurnal_amplitude >= 1.0 or profile.weekend_ratio <= 0.5",
    "profile.ramp_5m_p99 >= 1.5 and profile.floor_util <= 0.5",
    "profile.floor_util <= 0.5",
    "bill.io_share > 0.25",
    "bill.extended_support_hours > 0",
    "profile.quiet_hour_share >= 0.3",
    # §6.3
    "profile.latency_max_s > 1800",
    "(workload.invocation == 'sync' and profile.latency_max_s > 1800) or "
    "profile.latency_max_s > 5400",
    "k * profile.concurrency_p99 > 1000 or k * profile.rate_max_m / 60 > 10 * 1000",
    "profile.latency_max_s > 30",
    "profile.latency_max_s > 29",
    "profile.bytes_per_req_avg > 6 * 1024 * 1024",
    "node.nlb_present or node.apigw_websocket_on_bill or profile.conn_lifetime_est_s > 60 "
    "or node.idle_timeout_s > 60",
    "node.gpu_family",
    "node.platform == 'windows'",
    "node.platform == 'windows' and variant == 'arm64'",
    "workload.unit_vcpu > 32 or workload.unit_memory_gib > 244",
    "workload.mem_per_request_mb > 10240",
    "not price.region_priced",
    "node.lb_scheme == 'internal'",
    "answers.replaceable == 'no' or answers.replaceable == 'dont_know' or "
    "node.nonroot_volumes > 0 or (node.single_instance and not node.in_asg)",
    "answers.live == 'live' and answers.first_request_delay == 'no' and "
    "not workload.provisioned_concurrency",
    "answers.live == 'live' and answers.downtime == 'minutes' and "
    "scaling.ondemand_base < scaling.two_az_floor",
    "workload.singleton_task and not node.has_load_balancer and answers.live == 'live' and "
    "answers.downtime == 'minutes'",
    "node.ami_owner != 'amazon'",
    "not node.http_front_door",
    "workload.thread_safe_known and not workload.thread_safe",
    "node.rds_proxy_attached or node.global_cluster or node.logical_replication or "
    "node.provisioned_instance or workload.db_connections_min_positive or "
    "(answers.live == 'live' and answers.downtime in ('minutes', 'hours'))",
    "workload.ddb_switched_recently",
]


def test_every_adr_predicate_compiles() -> None:
    facts = load_facts()
    for src in ADR_PREDICATES:
        compile_expr(src, facts)


def test_facts_yaml_namespaces() -> None:
    facts = load_facts()
    prefixes = {name.split(".")[0] for name in facts}
    assert prefixes <= {
        "profile", "calib", "node", "workload", "bill", "answers", "scaling", "price",
        "k", "variant",
        "arch",  # ADR-023 §6 architecture moves M1-M12 (5b-MOVES; moves/arch_facts.yaml)
    }  # fmt: skip
    for name in ("calib.a", "calib.b", "calib.r2", "calib.se_b", "k", "variant"):
        assert name in facts
    # S43: observed units_h is used only to fit the calibration, so no predicate can read it.
    assert not any(name.endswith("units_h") for name in facts)


def test_kleene_matches_min_max_order() -> None:
    order = {F: 0, U: 1, T: 2}
    for x, y in itertools.product((T, F, U), repeat=2):
        assert order[AND[(x, y)]] == min(order[x], order[y])
        assert order[OR[(x, y)]] == max(order[x], order[y])


# --- review #168 I4: non-finite numbers are not facts ------------------------------------------


def test_non_finite_numbers_are_unknown() -> None:
    from decimal import Decimal

    nan, inf = float("nan"), float("inf")
    # A NaN or infinite fact is a fact we couldn't read: never a confident answer.
    for value in (nan, inf, -inf, Decimal("NaN"), Decimal("Infinity")):
        assert run("profile.x > 1", **{"profile.x": value}) is UNKNOWN, value
        assert run("profile.x <= 1", **{"profile.x": value}) is UNKNOWN, value
        assert run("profile.x == profile.x", **{"profile.x": value}) is UNKNOWN, value
    # Arithmetic that overflows or yields NaN is UNKNOWN too.
    assert run("1e999 - 1e999 > 0") is UNKNOWN
    assert run("1e999 - 1e999 <= 0") is UNKNOWN
    assert run("a * b > 1", a=1e308, b=1e308) is UNKNOWN
    assert run("-a < 0", a=inf) is UNKNOWN
    assert run("max(a, 1) > 0", a=nan) is UNKNOWN
    # Unknown stays harmless inside Kleene logic: a false conjunct still decides.
    assert run("profile.x > 1 and a", **{"profile.x": nan}, a=False) is False
    assert run("profile.x > 1 or a", **{"profile.x": nan}, a=True) is True


# --- review #168 M4: membership needs a literal sequence on the right -------------------------


def test_membership_needs_a_literal_sequence() -> None:
    assert run("node.platform in ('linux', 'windows')", **{"node.platform": "linux"}) is True
    assert run("node.platform not in ['linux']", **{"node.platform": "windows"}) is True
    # A substring test against a str fact or constant reads like membership but is not one.
    for src in ("'lin' in node.platform", "node.platform in 'linux-arm'", "a in b", "a in (b)"):
        with pytest.raises(ExprError, match="tuple or list"):
            compile_expr(src, DECLARED)
    # In a chain, only the `in` link needs the sequence.
    assert run("a < 3 in (1, 3)", a=1) is True
