"""The evidence pack: what the report's wording may say, as numbered facts (plan Task 25).

Task 26's wording (templates, then Claude) cites these ids and the validator compares its
numbers with them as strings, so every number here is already formatted (``report.copy``).

Fact ids:

- ``F-profile-<slug>-<feature>``: a workload's measured profile (requests a month, peak to
  mean, CPU and so on);
- ``F-cost-<slug>``: its cost over the bill period;
- ``F-price-<service>``: the Price List version each service was priced from;
- ``F-answer-<question>``: the application's answers;
- ``F-gate-eps``: how far the present model was from the bill;
- ``F-breakeven-<slug>-<option>``: where an option stops being cheaper (traffic multiples);
- ``F-commitment-<n>``: a held commitment (its kind, hourly amount and end date, never its id);
- ``F-couldnt-<key>``: what we couldn't see (Task 41).

Plan items are ``P-<slug>-<option or move id>`` (an option with a variant adds
``-<variant>``). Sections are ``summary`` and ``why:<P-id>`` for each recommended option the
customer may see.

**Customer pack from approved items only (review I5).** ``visible(e)`` says whether a
recommended option's numbers may be shown: the caller passes true for every option when review
is off, else only for one whose review is approved under its current decision key. A
recommended option that isn't visible is the item ``P-…`` with only ``{"status":
"being_checked"}``: no saving, payback, effort, break-even or a fact carrying them, and no
``why:`` section, so a summary written from this pack can't mention it. Tune moves and listed or
blocked options are always visible. The staff pack (``visible`` always true) is for the review
screen and is never sent to Claude.

**Names.** Without ``real_names`` the pack carries labels only (``report.labels``): no
resource name, ARN, id, tag or account id. Ids are kept out by construction: facts are built
from numbers, versions, answers and label slugs, and commitments are numbered.

Pure: no AWS, database or model calls.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, fields
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from cloudoptics.costmap.report.copy import money, money_range, months, number, share
from cloudoptics.costmap.report.labels import LabelMap, slug

if TYPE_CHECKING:
    from cloudoptics.costmap.deploy.plan import Plan
    from cloudoptics.costmap.deploy.replatform import OptionEval
    from cloudoptics.costmap.deploy.tune import MoveEval
    from cloudoptics.costmap.deploy.types import DeployContext, Range

__all__ = ["BEING_CHECKED", "Pack", "build_pack", "pack_json"]

BEING_CHECKED = "being_checked"

#: Profile features in the pack: plain measured values a sentence may quote.
PROFILE_FEATURES = (
    "req_month",
    "rate_mean_h",
    "peak_to_mean_h",
    "latency_avg_s",
    "diurnal_amplitude",
    "weekend_ratio",
    "zero_hour_share",
    "busy_share",
    "cpu_avg",
)
SHARES = frozenset({"zero_hour_share", "busy_share", "cpu_avg", "weekend_ratio"})


@dataclass(frozen=True)
class Pack:
    facts: dict[str, object]
    items: dict[str, object]
    sections: tuple[str, ...]
    labels: LabelMap
    real_names: bool


def _range(r: Range | None) -> dict[str, str] | None:
    if r is None:
        return None
    return {
        "p10": money(r.p10),
        "p50": money(r.p50),
        "p90": money(r.p90),
        "text": money_range(r.p10, r.p50, r.p90),
    }


def _effort(days: tuple[float, float, float] | None) -> dict[str, str] | None:
    if days is None:
        return None
    low, likely, high = days
    return {"low": number(low), "likely": number(likely), "high": number(high)}


def _item_id(label_slug: str, item: str, variant: str = "") -> str:
    """``P-<label slug>-<option or move id>``, then ``-<variant>`` (slugged) when it has one."""
    return f"P-{label_slug}-{item}-{slug(variant)}" if variant else f"P-{label_slug}-{item}"


def _move(m: MoveEval) -> dict[str, object]:
    out: dict[str, object] = {"kind": "move", "move": m.move_id, "status": m.status}
    if m.reason_key:
        out["reason_key"] = m.reason_key
    if m.saving is not None:
        out["saving_month"] = _range(m.saving)
    if m.one_off is not None:
        out["one_off"] = _range(m.one_off)
    if m.payback is not None:
        out["payback"] = {
            "p10": months(m.payback.p10),
            "p50": months(m.payback.p50),
            "p90": months(m.payback.p90),
        }
    if m.effort_days is not None:
        out["effort_days"] = _effort(m.effort_days)
    if m.stranded_usd is not None:
        out["stranded"] = money(m.stranded_usd)
    return out


def _option(e: OptionEval, show: bool) -> dict[str, object]:
    if e.status == "recommended" and not show:
        return {"status": BEING_CHECKED}
    out: dict[str, object] = {
        "kind": "option",
        "option": e.option_id,
        "variant": e.variant,
        "status": e.status,
    }
    if e.move_id:
        out["move"] = e.move_id
    if e.reason_key:
        out["reason_key"] = e.reason_key
    if e.saving is not None:
        out["saving_month"] = _range(e.saving)
    if e.one_off is not None:
        out["one_off"] = _range(e.one_off)
    if e.payback is not None:
        out["payback"] = {
            "p10": months(e.payback.p10),
            "p50": months(e.payback.p50),
            "p90": months(e.payback.p90),
        }
    if e.effort_days is not None:
        out["effort_days"] = _effort(e.effort_days)
    if e.confidence is not None:
        out["confidence"] = e.confidence
    if e.vetoes:
        out["vetoes"] = sorted({h.veto_id for h in e.vetoes})
    return out


def _breakeven(e: OptionEval) -> dict[str, object] | None:
    b = e.break_even
    if b is None or not b.computed:
        return None
    out: dict[str, object] = {"state": b.state}
    if b.crossings:
        out["crossings"] = [
            {"times_today": number(c.k), "alt_cheaper_above": c.alt_cheaper_above}
            for c in b.crossings
        ]
    return out


def _profile(ctx: DeployContext) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in PROFILE_FEATURES:
        value = getattr(ctx.features, name, None)
        if isinstance(value, int | float):
            out[name] = share(value) if name in SHARES else number(float(value))
    return out


def build_pack(
    plan: Plan,
    contexts: Sequence[DeployContext],
    labels: LabelMap,
    *,
    real_names: bool,
    visible: Callable[[OptionEval], bool],
) -> Pack:
    """The pack for ``plan`` (module docstring)."""
    facts: dict[str, object] = {}
    items: dict[str, object] = {}
    sections: list[str] = ["summary"]
    by_id = {c.workload.workload_id: c for c in contexts}
    ordered = sorted(contexts, key=lambda c: c.workload.workload_id)
    for ctx in ordered:
        s = slug(labels.by_id[ctx.workload.workload_id])
        for name, value in _profile(ctx).items():
            facts[f"F-profile-{s}-{slug(name)}"] = value
        facts[f"F-cost-{s}"] = money(ctx.workload.month_cost_usd)
    if ordered:
        answers = ordered[0].answers
        for f in fields(answers):
            value = getattr(answers, f.name)
            if value is not None:
                facts[f"F-answer-{slug(f.name)}"] = value
        versions = _price_versions(ordered)
        for service, version in sorted(versions.items()):
            facts[f"F-price-{slug(service)}"] = version
        held = sorted(
            {h for c in ordered for h in c.held},
            key=lambda h: (h.kind, h.ends_at, h.hourly_usd, h.commitment_id),
        )
        for n, h in enumerate(held, start=1):
            facts[f"F-commitment-{n}"] = {
                "kind": h.kind,
                "hourly": money(h.hourly_usd),
                "ends": h.ends_at.date().isoformat(),
            }
    if plan.gate.eps is not None:
        facts["F-gate-eps"] = share(abs(plan.gate.eps))
    for key in plan.couldnt_see:
        facts[f"F-couldnt-{slug(key)}"] = key
    for wp in plan.workloads:
        if wp.workload_id not in by_id:
            continue
        s = slug(labels.by_id[wp.workload_id])
        for m in wp.tune:
            items[_item_id(s, m.move_id)] = _move(m)
        for e in wp.options:
            show = e.status != "recommended" or visible(e)
            pid = _item_id(s, e.option_id, e.variant)
            items[pid] = _option(e, show)
            if not show:
                continue
            breakeven = _breakeven(e)
            if breakeven is not None:
                facts[f"F-breakeven-{s}-{slug(e.option_id)}"] = breakeven
            if e.status == "recommended":
                sections.append(f"why:{pid}")
    return Pack(
        facts=facts,
        items=items,
        sections=tuple(sections),
        labels=labels,
        real_names=real_names,
    )


def _price_versions(contexts: Sequence[DeployContext]) -> dict[str, str]:
    """The Price List version of each service and Region the rate card holds
    (``RateCard.versions``), keyed ``<service>-<region>``."""
    out: dict[str, str] = {}
    for c in contexts:
        for service, regions in c.rates.versions().items():
            for region, version in sorted(regions.items()):
                out.setdefault(f"{service}-{region}", version)
    return out


def _json(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(f"not in a pack: {type(value).__name__}")


def pack_json(pack: Pack) -> str:
    """The pack as canonical JSON (sorted keys, no spaces): what the wording step reads.
    The legend is ours and never part of it."""
    return json.dumps(
        {
            "facts": pack.facts,
            "items": pack.items,
            "sections": list(pack.sections),
            "labels": sorted(label for label, _ in pack.labels.legend),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json,
    )
