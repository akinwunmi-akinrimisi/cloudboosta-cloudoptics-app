"""The veto engine at every traffic level (ADR-024 §6.3, §4.5; plan Task 21).

Reads only Task 10 (``Catalogue``, ``Veto``; the outcome rule of ``evaluate_veto``) and Task 13
(``DeployContext.facts(k)``, ``K_GRID``, ``Stretch``). Nothing here waits for PR 6.

**Three-valued.** A veto rule is evaluated with Kleene logic: true is ``blocked`` (a veto on a
quota AWS can raise, ``adjustable``, is a ``caveat`` instead: X20, #174 review I1); unknown follows
``on_unknown`` (``block`` gives ``unknown_block``, "couldn't check"; ``caveat`` gives ``caveat``,
allowed with confidence capped at medium and a "before you move" line); false is ``clear`` and is
left out of the hits.

**Which vetoes apply.** Every veto whose ``applies_to`` names the option (or ``any``). There
are no move-level vetoes (#174 review I5, 22 Dec 2026): V-LOCAL-STATE applies to every option
that can replace servers and exempts, inside its own rule, the sources with no disk of their own
(Lambda, App Runner, ECS on Fargate). So it fails closed: a move added later that replaces
servers is held until question 5 is answered, without having to list it in ``requires``.

**Traffic level.** ``DeployContext.facts(k)`` multiplies the demand facts (concurrency, rates,
requests) by ``k``. The catalogue rules therefore never multiply them by ``k`` again:
V-LAMBDA-CONCURRENCY was ``k * profile.concurrency_p99 > 1000``, which would have squared ``k``;
it now reads ``profile.concurrency_p99 > 1000`` (changed in this task; a test guards every rule).

**AWS limits this engine applies** (read on the live pages on 22 Dec 2026; the dated quotes the
catalogue holds are in ``options/vetoes.yaml``):

- Lambda function timeout, https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html:
  "1,800 seconds (30 minutes). For functions using AWS Lambda Managed Instances, asynchronous
  invocations and event source mapping invocations (except Amazon MQ and Amazon DocumentDB)
  support a maximum allowed value of 5,400 seconds (90 minutes)." Confirmed: V-LAMBDA-TIMEOUT
  1,800 s; V-LAMBDA-TIMEOUT-LMI 1,800 s sync, 5,400 s async and event source mappings.
- Lambda concurrency, https://docs.aws.amazon.com/lambda/latest/dg/lambda-concurrency.html:
  "By default, Lambda provides your account with a total concurrency limit of 1,000 concurrent
  executions across all Event Functions in an AWS Region." and "Lambda enforces a requests per
  second limit that's equal to 10 times your account concurrency." Confirmed: V-LAMBDA-CONCURRENCY
  ``concurrency_p99 > 1000`` or ``rate_max_m / 60 > 10 * 1000``. The quotas page: "Concurrent
  executions | 1,000 | Tens of thousands" and "New AWS accounts have reduced concurrency and
  memory quotas for Lambda Functions": an adjustable quota, so a caveat (X20). The account's own
  quota (GetAccountSettings) is not read in S5b: a follow-up.
- Lambda payload and memory (same quotas page): "6 MB each for request and response
  (synchronous)"; "128 MB to 10,240 MB, in 1-MB increments." Confirmed: V-PAYLOAD, V-LAMBDA-MEM.
- API Gateway HTTP APIs,
  https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-quotas.html: "Maximum
  integration timeout | 30 seconds | No" and "Payload size | 10 MB | No". Confirmed.
- API Gateway REST APIs,
  https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-execution-service-limits-table.html:
  "50 milliseconds - 29 seconds for all integration types" and "Payload size | 10 MB | No".
  The integration timeout can be increased for Regional and private APIs ("Yes *"; "You can raise
  the integration timeout to greater than 29 seconds, but this might require a reduction in your
  Region-level throttle quota for your account.") but not for edge-optimized ones ("No"). So
  V-APIGW-TIMEOUT holds HTTP APIs over 30 s and edge-optimized REST APIs over 29 s; Regional and
  private REST APIs over 29 s get the caveat V-APIGW-REST-TIMEOUT (X20).

**DC11** (read 22 Dec 2026):

- WebSocket APIs,
  https://docs.aws.amazon.com/apigateway/latest/developerguide/apigateway-execution-service-websocket-limits-table.html:
  "Connection duration for WebSocket API | 2 hours | No"; "Idle Connection Timeout | 10 minutes |
  No"; "Message payload size | 128 KB". No S5b option moves an app onto a WebSocket API, so
  these enter no veto; a WebSocket API on the bill already feeds V-LONG-CONN
  (``apigw_websocket_on_bill``).
- Function URL payload: https://docs.aws.amazon.com/lambda/latest/dg/urls-invocation.html states
  no payload limit of its own ("The request and response event formats follow the same schema as
  the Amazon API Gateway payload format version 2.0"). So V-PAYLOAD gets **no** function-URL row;
  the Lambda synchronous 6 MB limit above applies to the function behind it.

**DC31** (read 22 Dec 2026), **not used** by any S5b veto:

- ALB quotas, https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-limits.html:
  "Rules per Application Load Balancer (excluding default rules) | 100"; "Target Groups per
  Application Load Balancer | 100"; "Targets per Target Group per Region (Lambda functions) | 1".
  No S5b move adds rules or target groups beyond one per workload.
- NLB idle timeout, https://docs.aws.amazon.com/elasticloadbalancing/latest/network/update-idle-timeout.html:
  "The default idle timeout value for TCP flows is 350 seconds." No S5b option puts an NLB in
  front; an NLB already present feeds V-LONG-CONN (``node.nlb_present``).

Pure (S40): no AWS, database or model calls. Deterministic (S49): hits sorted by veto id,
stretches by (k, veto id); the order of the facts never matters.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from cloudoptics.costmap.deploy.types import K_GRID, DeployContext, Stretch
from cloudoptics.costmap.options.catalogue import Catalogue, CatalogueError, VetoOutcome
from cloudoptics.costmap.options.expr import UNKNOWN, Expr, compile_expr, fact_specs
from cloudoptics.costmap.options.schema import Veto
from cloudoptics.costmap.report.copy import VETO_COULDNT_CHECK, VETO_FIX

#: ``applies_to`` entry meaning every option.
ANY = "any"
#: facts.yaml's types and allowed values (which values ``_deciding`` tries).
_SPECS = fact_specs()
#: Facts S5b never reads (facts.yaml says so): a veto unknown on one of them has no fix.
NOT_READ = frozenset({"workload.thread_safe_known", "workload.thread_safe"})
#: Database settings that stop Aurora auto-pause and that we don't read yet (no S5b template
#: reads DB cluster parameters): the fix says what to check in the meantime (#174 review I4).
AURORA_SETTINGS = frozenset(
    {
        "node.logical_replication",
        "node.binlog_replication",
        "node.zero_etl_integration",
        "node.babelfish",
    }
)
#: Workload facts that come from CloudWatch rather than the map snapshot.
_TRAFFIC_WORKLOAD = frozenset(
    {"workload.db_connections_min_positive", "workload.mem_per_request_mb"}
)


@dataclass(frozen=True)
class VetoHit:
    """One veto that did not clear. ``unknown``: the facts we couldn't read (for
    ``unknown_block`` and an unknown ``caveat``), sorted."""

    veto_id: str
    outcome: VetoOutcome
    reason: str
    before_you_move: str | None
    unknown: tuple[str, ...] = ()
    #: Where the fixes of an ``unknown_block`` are done (``FIX_LINKS``; the same places as the
    #: "what we couldn't see" rows), in order, each once.
    links: tuple[str, ...] = ()
    #: A caveat of an ``adjustable`` veto (an AWS quota the customer can ask to raise): these
    #: count as one caveat together in ``confidence_cap`` (X20a).
    quota: bool = False


def _rule(veto: Veto, option_id: str, cat: Catalogue) -> Expr:
    src = veto.rule_for(option_id)
    expr = cat.compiled.get(src)
    return expr if expr is not None else compile_expr(src, cat.facts)


def _near(veto: Veto, option_id: str, facts: Mapping[str, object], cat: Catalogue) -> bool:
    """The veto's ``near`` rule holds: an average within twice a per-second or per-request
    limit (#174 review M2)."""
    if veto.near is None:
        return False
    src = veto.near.rule_for(option_id)
    expr = cat.compiled.get(src) or compile_expr(src, cat.facts)
    return expr.eval(facts) is True


def outcome(
    veto: Veto, option_id: str, variant: str, facts: Mapping[str, object], cat: Catalogue
) -> VetoOutcome:
    """``evaluate_veto`` with the option's own rule, from the catalogue's compiled cache."""
    facts = {**facts, "variant": variant}
    result = _rule(veto, option_id, cat).eval(facts)
    if result is UNKNOWN:
        return "unknown_block" if veto.on_unknown == "block" else "caveat"
    if not isinstance(result, bool):
        raise CatalogueError(f"{veto.id}: when gave {result!r}; it must be true, false or unknown")
    if not result:
        return "caveat" if _near(veto, option_id, facts, cat) else "clear"
    return "caveat" if veto.adjustable else "blocked"


def _is_unknown(value: object) -> bool:
    return value is None or value is UNKNOWN


#: Numbers tried for an unread number: below, at and above any threshold a rule uses.
_NUMBERS = (-1e18, 0.0, 1e18)


def _candidates(name: str, expr: Expr) -> tuple[object, ...]:
    """The values tried for an unread fact: its allowed values (and the strings the rule
    compares it with), true and false, or numbers on either side of any threshold."""
    spec = _SPECS.get(name, {})
    kind = spec.get("type")
    if kind == "bool":
        return (True, False)
    if kind == "str":
        compared = sorted(v for n, v in expr.literals if n == name)
        return (*spec.get("values", ()), *compared, "")
    return _NUMBERS


def _deciding(expr: Expr, facts: Mapping[str, object], unread: Sequence[str]) -> tuple[str, ...]:
    """The unread facts whose value alone would change the outcome (#174 review M1): another
    unread fact that can't (an ASG's launch type for V-LOCAL-STATE) is left out, so the fix
    text names only what clears it. When no single fact decides (they matter only together),
    all of them are kept."""
    now = expr.eval(facts)
    out = [
        name
        for name in unread
        if any(expr.eval({**facts, name: value}) != now for value in _candidates(name, expr))
    ]
    return tuple(out) if out else tuple(unread)


#: The "what we couldn't see" link (``routes.CouldntSeeLink``) of a fix, where it has one.
FIX_LINKS: Mapping[str, str] = {
    "read_limit": "cw_limit",
    "scaling": "map_role",
    "snapshot": "refresh",
    "volumes": "refresh",
}


def _traffic_fix(name: str, facts: Mapping[str, object]) -> str:
    """Why a traffic fact is missing decides its fix (#174 review I3): response times that
    nothing in front records (an ASG with no load balancer) never come; a month whose
    CloudWatch read limit is reached waits for the limit; otherwise reading is off or not done
    yet, or CloudWatch recorded nothing."""
    if name.startswith("profile.latency_") and facts.get("node.latency_recorded") is False:
        return "no_front_door"
    if facts.get("profile.read_paused") is True:
        return "read_limit"
    return "traffic_off" if not facts.get("profile.history_days") else "traffic_none"


def fix_key(name: str, facts: Mapping[str, object]) -> str:
    """The ``VETO_FIX`` key for a fact we couldn't read: what clears it."""
    if name in NOT_READ:
        return "not_read"
    if name in AURORA_SETTINGS:
        return "aurora_settings"
    if name == "answers.replaceable":
        return "answer_q5"
    # An ECS launch type still unread: a snapshot without the service's launch settings is
    # read again by a refresh; one whose capacity providers we can't map is not, so the text
    # says so and that the move stays held (#174 review round 2, 2).
    if name == "workload.launch_type":
        return "snapshot" if facts.get("workload.launch_settings_read") is False else "launch_type"
    if name == "answers.first_request_delay":
        return "answer_q6"
    if name == "node.nonroot_volumes":
        return "volumes"
    namespace = name.split(".", 1)[0]
    if namespace == "answers":
        return "answer_four"
    if namespace in ("profile", "calib") or name in _TRAFFIC_WORKLOAD:
        return _traffic_fix(name, facts)
    if namespace in ("node", "workload"):
        return "snapshot"
    if namespace == "scaling":
        return "scaling"
    if namespace == "price":
        return "price"
    raise KeyError(f"no fix for fact {name}")


def _fix_keys(unknown: Sequence[str], facts: Mapping[str, object]) -> list[str]:
    keys: list[str] = []
    for name in unknown:
        key = fix_key(name, facts)
        if key not in keys:
            keys.append(key)
    if "not_read" in keys:  # nothing else would clear it
        keys = ["not_read"]
    return keys


def _couldnt_check(unknown: Sequence[str], facts: Mapping[str, object]) -> str:
    keys = _fix_keys(unknown, facts)
    return " ".join([VETO_COULDNT_CHECK, *(VETO_FIX[k] for k in keys)])


def _applicable(option_id: str, cat: Catalogue) -> list[Veto]:
    if option_id not in cat.options:
        raise KeyError(f"unknown option {option_id}")
    return sorted(
        (v for v in cat.vetoes.values() if option_id in v.applies_to or ANY in v.applies_to),
        key=lambda v: v.id,
    )


def vetoes_at(
    option_id: str,
    variant: str,
    facts: Mapping[str, object],
    cat: Catalogue,
) -> tuple[VetoHit, ...]:
    """Every veto that applies to the option, sorted by id; ``clear`` hits omitted. ``facts``
    is ``DeployContext.facts(k)``; ``variant`` overrides any ``variant`` in it."""
    hits: list[VetoHit] = []
    for veto in _applicable(option_id, cat):
        got = outcome(veto, option_id, variant, facts, cat)
        if got == "clear":
            continue
        expr = _rule(veto, option_id, cat)
        names = expr.names - {"k", "variant"}
        unread = sorted(n for n in names if _is_unknown(facts.get(n)))
        unknown = _deciding(expr, {**facts, "variant": variant}, unread)
        links: tuple[str, ...] = ()
        quota = got == "caveat" and veto.adjustable
        if got == "caveat" and veto.near and expr.eval({**facts, "variant": variant}) is False:
            near = veto.near  # within twice the limit (M2): the near rule's own words
            hits.append(VetoHit(veto.id, got, near.reason, near.before_you_move, quota=quota))
            continue
        if got == "unknown_block":
            reason = _couldnt_check(unknown, facts)
            fixes = _fix_keys(unknown, facts)
            links = tuple(dict.fromkeys(FIX_LINKS[k] for k in fixes if k in FIX_LINKS))
        elif got == "caveat" and unknown and veto.unknown_reason:
            # Round 2, finding 1: the rule is unknown, so the limit is not stated as a fact.
            hits.append(
                VetoHit(
                    veto.id,
                    got,
                    veto.unknown_reason,
                    veto.unknown_before_you_move,
                    unknown,
                    quota=quota,
                )
            )
            continue
        else:
            reason = veto.reason
            if got == "blocked":
                unknown = ()
        line = veto.before_you_move_for(option_id)
        hits.append(VetoHit(veto.id, got, reason, line, unknown, links, quota))
    return tuple(hits)


def blocks(hits: Sequence[VetoHit]) -> bool:
    """True when any hit is ``blocked`` or ``unknown_block``."""
    return any(h.outcome in ("blocked", "unknown_block") for h in hits)


def caveats(hits: Sequence[VetoHit]) -> tuple[str, ...]:
    """The "before you move" lines of ``caveat`` hits, in hit order, each once."""
    out: list[str] = []
    for h in hits:
        if h.outcome == "caveat" and h.before_you_move and h.before_you_move not in out:
            out.append(h.before_you_move)
    return tuple(out)


def confidence_cap(hits: Sequence[VetoHit]) -> Literal["medium", "low"] | None:
    """The cap the caveats put on confidence (ADR-024 §6.1: High needs no caveat, Medium
    allows one, Low otherwise). All adjustable-quota caveats together count as one (X20a):
    quota caveats alone cap at medium and never compound to low. Ranking (Task 23) and judge
    (d) (Task 24) call this rather than counting caveats themselves."""
    cav = [h for h in hits if h.outcome == "caveat"]
    count = sum(1 for h in cav if not h.quota) + any(h.quota for h in cav)
    return None if count == 0 else "medium" if count == 1 else "low"


def _runs(
    at: Callable[[float], Iterable[tuple[str, str | None]]], grid: Sequence[float]
) -> tuple[Stretch, ...]:
    """Contiguous runs of ``grid`` per (veto id, line) that ``at(k)`` returns, sorted by (start,
    veto id, end)."""
    open_at: dict[tuple[str, str | None], float] = {}
    last_k: dict[tuple[str, str | None], float] = {}
    out: list[Stretch] = []
    for k in grid:
        now = set(at(k))
        for key in sorted(set(open_at) - now, key=lambda x: (x[0], x[1] or "")):
            out.append(Stretch(open_at.pop(key), last_k[key], *key))
        for key in now:
            open_at.setdefault(key, k)
            last_k[key] = k
    for key, start in open_at.items():
        out.append(Stretch(start, last_k[key], *key))
    return tuple(sorted(out, key=lambda s: (s.k_lo, s.veto_id, s.k_hi)))


#: The hits at traffic multiple k: ``vetoes_at`` on ``ctx.facts(k)``, or a caller's memo of it
#: (plan Task 23: break-even and the caveat stretches ask the same grid points).
HitsAt = Callable[[float], Sequence[VetoHit]]


def hits_at(option_id: str, variant: str, ctx: DeployContext, cat: Catalogue) -> HitsAt:
    """``vetoes_at`` at each k, worked out once per k (the facts at k are fixed for a context)."""
    seen: dict[float, tuple[VetoHit, ...]] = {}

    def at(k: float) -> tuple[VetoHit, ...]:
        k = float(k)
        if k not in seen:
            seen[k] = vetoes_at(option_id, variant, ctx.facts(k), cat)
        return seen[k]

    return at


def _blocking(hits: Sequence[VetoHit]) -> tuple[str, ...]:
    return tuple(h.veto_id for h in hits if h.outcome in ("blocked", "unknown_block"))


def stretches(
    option_id: str,
    variant: str,
    ctx: DeployContext,
    cat: Catalogue,
    grid: Sequence[float] = K_GRID,
    *,
    hits: HitsAt | None = None,
) -> tuple[Stretch, ...]:
    """Contiguous runs of ``grid`` where a veto blocks the option, one run list per veto id
    (demand facts scaled by k through ``ctx.facts(k)``), sorted by (start, veto id). ``hits``
    is a memo of ``hits_at`` for the same option and context."""
    at = hits or hits_at(option_id, variant, ctx, cat)
    return _runs(lambda k: ((v, None) for v in _blocking(at(k))), grid)


def caveat_stretches(
    option_id: str,
    variant: str,
    ctx: DeployContext,
    cat: Catalogue,
    grid: Sequence[float] = K_GRID,
    *,
    hits: HitsAt | None = None,
) -> tuple[Stretch, ...]:
    """Contiguous runs of ``grid`` where a veto is a caveat for the option, each with the
    "before you move" line shown there (#174 review round 2, 4). With no demand-driven hard
    veto in the catalogue (X20), these carry the k-dependence: break-even and the report say
    "at more than N times today's traffic, ask AWS to raise ..." from them. ``hits`` as in
    ``stretches``."""
    found = hits or hits_at(option_id, variant, ctx, cat)

    def at(k: float) -> list[tuple[str, str | None]]:
        return [(h.veto_id, h.before_you_move) for h in found(k) if h.outcome == "caveat"]

    return _runs(at, grid)


def vetoed_at(
    option_id: str,
    variant: str,
    ctx: DeployContext,
    cat: Catalogue,
    *,
    hits: HitsAt | None = None,
) -> Callable[[float], tuple[str, ...]]:
    """The callable ``break_even`` (Task 18) takes: the ids of the vetoes blocking the option at
    traffic multiple ``k``, sorted (empty when nothing blocks). ``hits`` as in ``stretches``."""
    found = hits or hits_at(option_id, variant, ctx, cat)

    def at(k: float) -> tuple[str, ...]:
        return _blocking(found(k))

    return at


def caveats_at(
    option_id: str,
    variant: str,
    ctx: DeployContext,
    cat: Catalogue,
) -> Callable[[float], tuple[str, ...]]:
    """Like ``vetoed_at``: the ids of the vetoes that are caveats for the option at traffic
    multiple ``k``, sorted (#174 review round 2, 4)."""

    def at(k: float) -> tuple[str, ...]:
        hits = vetoes_at(option_id, variant, ctx.facts(k), cat)
        return tuple(sorted({h.veto_id for h in hits if h.outcome == "caveat"}))

    return at
