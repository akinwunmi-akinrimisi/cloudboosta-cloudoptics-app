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
- ``F-breakeven-<slug>-<option>[-<variant>]``: where an option (each variant its own fact)
  stops being cheaper (traffic multiples);
- ``F-commitment-<n>``: a held commitment (its kind, hourly amount and end date, never its id);
- ``F-couldnt-<key>``: what we couldn't see (Task 41).

Plan items are ``P-<slug>-<option or move id>`` (an option with a variant adds
``-<variant>``). Each item carries its ``item_id`` (``plan_item_id``: the option id,
``<option>/<variant>`` with a variant, or the move id), the id a build request and a review are
keyed on, so a ``P-`` id maps to exactly one plan item and back. Sections are ``summary`` and
``why:<P-id>`` for each recommended option the customer may see.

**Numbers** are the Task 26 formatters' strings (``report.copy``): a range's P10, P50 and P90
in its one style plus its ``text``; payback months and effort the same way. Profile shares
(0 to 1) are percentages, ``cpu_avg`` is already a percentage (0 to 100), and
``weekend_ratio`` says how much more or less traffic weekends get.

**Customer pack from approved items only (review I5).** ``visible(e)`` says whether a
recommended option's numbers may be shown: the caller passes true for every option when review
is off, else only for one whose review is approved under its current decision key. A
recommended option that isn't visible is the item ``P-…`` with only ``{"status":
"being_checked"}``: no saving, payback, effort, break-even or a fact carrying them, and no
``why:`` section, so a summary written from this pack can't mention it. Tune moves and listed or
blocked options are always visible. A recommended option whose rejection by Cloudboosta stands
under its key (``rejected(e)``, ``deploy_reviews`` step 1) is left out whatever ``visible`` says
(review off included; #192 follow-up): it is not a recommendation, and the report names it on
its own, with no number. The staff pack
(``visible`` always true) is for the review screen and is never sent to Claude.

**Titles (Task 26).** A shown option or move carries its catalogue ``title``, the words the
wording names it by; a pending item doesn't.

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

from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.report.copy import (
    BEING_CHECKED,
    fmt_days,
    fmt_k,
    fmt_money,
    fmt_months,
    fmt_number,
    fmt_payback,
    fmt_pct,
    fmt_range,
    fmt_range_parts,
    fmt_weekend,
)
from cloudoptics.costmap.report.labels import LabelMap, slug

if TYPE_CHECKING:
    from cloudoptics.costmap.deploy.payback import PaybackRange
    from cloudoptics.costmap.deploy.plan import Plan
    from cloudoptics.costmap.deploy.replatform import OptionEval
    from cloudoptics.costmap.deploy.tune import MoveEval
    from cloudoptics.costmap.deploy.types import DeployContext, Range

__all__ = ["BEING_CHECKED", "Pack", "build_pack", "pack_json", "plan_item_id"]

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
#: Shares from 0 to 1, shown as percentages.
SHARES = frozenset({"zero_hour_share", "busy_share"})
#: Already percentages from 0 to 100 (``profile/features.py``: CloudWatch's CPUUtilization).
PERCENTS = frozenset({"cpu_avg"})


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
    p10, p50, p90 = fmt_range_parts(r)
    return {"p10": p10, "p50": p50, "p90": p90, "text": fmt_range(r)}


def _payback(p: PaybackRange) -> dict[str, str]:
    return {
        "p10": fmt_months(p.p10),
        "p50": fmt_months(p.p50),
        "p90": fmt_months(p.p90),
        "text": fmt_payback(p),
    }


def _effort(days: tuple[float, float, float] | None) -> dict[str, str] | None:
    if days is None:
        return None
    low, likely, high = days
    return {
        "low": fmt_number(low),
        "likely": fmt_number(likely),
        "high": fmt_number(high),
        "text": fmt_days(days),
    }


def plan_item_id(e: OptionEval | MoveEval) -> str:
    """A plan item's id: the option id (``<option>/<variant>`` with a variant), or the move id.
    Build requests and pack items carry it (``P-`` ids map to it one to one)."""
    option_id = getattr(e, "option_id", None)
    if option_id is None:
        return str(e.move_id)
    variant = getattr(e, "variant", "")
    return f"{option_id}/{variant}" if variant else str(option_id)


def _pack_id(label_slug: str, item: str, variant: str = "") -> str:
    """``P-<label slug>-<option or move id>``, then ``-<variant>`` (slugged) when it has one."""
    return f"P-{label_slug}-{item}-{slug(variant)}" if variant else f"P-{label_slug}-{item}"


def _title(kind: str, item: str) -> str | None:
    """The catalogue title of an option or a move (Task 26: the wording names an item by it)."""
    if kind == "option":
        option = load_catalogue().options.get(item)
        return None if option is None else option.title
    move = load_moves().moves.get(item)
    return None if move is None else move.title


def _move(m: MoveEval) -> dict[str, object]:
    out: dict[str, object] = {
        "kind": "move",
        "item_id": plan_item_id(m),
        "move": m.move_id,
        "status": m.status,
    }
    title = _title("move", m.move_id)
    if title is not None:
        out["title"] = title
    if m.reason_key:
        out["reason_key"] = m.reason_key
    if m.saving is not None:
        out["saving_month"] = _range(m.saving)
    if m.one_off is not None:
        out["one_off"] = _range(m.one_off)
    if m.payback is not None:
        out["payback"] = _payback(m.payback)
    if m.effort_days is not None:
        out["effort_days"] = _effort(m.effort_days)
    if m.stranded_usd is not None:
        out["stranded"] = fmt_money(m.stranded_usd)
    return out


def _option(e: OptionEval, show: bool) -> dict[str, object]:
    if e.status == "recommended" and not show:
        return {"item_id": plan_item_id(e), "status": BEING_CHECKED}
    out: dict[str, object] = {
        "kind": "option",
        "item_id": plan_item_id(e),
        "option": e.option_id,
        "variant": e.variant,
        "status": e.status,
    }
    title = _title("option", e.option_id)
    if title is not None:
        out["title"] = title
    if e.move_id:
        out["move"] = e.move_id
    if e.reason_key:
        out["reason_key"] = e.reason_key
    if e.saving is not None:
        out["saving_month"] = _range(e.saving)
    if e.one_off is not None:
        out["one_off"] = _range(e.one_off)
    if e.payback is not None:
        out["payback"] = _payback(e.payback)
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
            {
                "times_today": fmt_number(c.k),
                "text": fmt_k(c.k),
                "alt_cheaper_above": c.alt_cheaper_above,
            }
            for c in b.crossings
        ]
    return out


def _profile(ctx: DeployContext) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in PROFILE_FEATURES:
        value = getattr(ctx.features, name, None)
        if not isinstance(value, int | float):
            continue
        if name in SHARES:
            out[name] = fmt_pct(Decimal(str(value)))
        elif name in PERCENTS:
            out[name] = fmt_pct(Decimal(str(value)) / 100)
        elif name == "weekend_ratio":
            out[name] = fmt_weekend(float(value))
        else:
            out[name] = fmt_number(float(value))
    return out


def build_pack(
    plan: Plan,
    contexts: Sequence[DeployContext],
    labels: LabelMap,
    *,
    real_names: bool,
    visible: Callable[[OptionEval], bool],
    rejected: Callable[[OptionEval], bool] | None = None,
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
        facts[f"F-cost-{s}"] = fmt_money(ctx.workload.month_cost_usd)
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
                "hourly": fmt_money(h.hourly_usd),
                "ends": h.ends_at.date().isoformat(),
            }
    if plan.gate.eps is not None:
        facts["F-gate-eps"] = fmt_pct(abs(plan.gate.eps))
    for key in plan.couldnt_see:
        facts[f"F-couldnt-{slug(key)}"] = key
    for wp in plan.workloads:
        if wp.workload_id not in by_id:
            continue
        s = slug(labels.by_id[wp.workload_id])
        for m in wp.tune:
            items[_pack_id(s, m.move_id)] = _move(m)
        for e in wp.options:
            if rejected is not None and rejected(e):
                continue  # Cloudboosta's rejection stands: not a recommendation (#192 review)
            show = e.status != "recommended" or visible(e)
            pid = _pack_id(s, e.option_id, e.variant)
            items[pid] = _option(e, show)
            if not show:
                continue
            breakeven = _breakeven(e)
            if breakeven is not None:
                # One fact per option and variant, named like its item (#185 review I2).
                facts[f"F-breakeven-{pid.removeprefix('P-')}"] = breakeven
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
