"""What the deployment advice screens show, from a stored report (plan Task 27; ADR-024 §10).

Pure: no database, AWS or model call. ``deploy_routes`` reads the latest ready report and hands
its stored plan (``map_report.plan``, ``plan.canonical`` of the ``Plan``), its option rows'
reviews, the customer pack and the stored wording here.

**The review gate (S47, X5, FQ1; #192 review).** A recommended option is gated when it needed
review when its report was made (``review_needed``) **or** ``costmap_deploy_review`` is on now,
and a gated option shows its numbers only when its report row's ``review`` is ``approved``
(``deploy_reviews`` step 4, the same decision as the customer pack). So the gate fails closed
both ways: turning review off reveals nothing until the next report, and turning it on hides at
once the recommendations of a report made with review off (their rows have no ``review``); the
next report (the daily profile queues one) queues them for review. A row with no stored review
(a report from before 0074, or one made with review off) is never shown as approved. A hidden
row keeps only what names it (option, title, move, variant, status) and has every number, plan
and narrative field null; its detail and break-even answer 404. Its ``review`` is ``pending``
("Being checked by Cloudboosta"), or ``rejected`` when Cloudboosta's rejection stands under its
key ("Not recommended after Cloudboosta's review": not a recommendation and not in the queue; a
new decision key queues it again). A row stored ``rejected`` is hidden whatever the setting
(the report job stores it with review off too; #192 follow-up). The report drops what the
gate hides now: no why: section, no break-even fact and no sentence with a number for it, and
says "being checked" or "not recommended after review" instead. When the gate changes anything
in the stored pack, every stored section (the summary and each why:) is template text from the
gated pack, since any of them may quote what is hidden now (a why: may name another part's
figures), and the report has no model id (#192 follow-up).
Approved rows say ``review: "approved"`` ("Reviewed by Cloudboosta"). Tune moves are never
gated (M17 Spot included, FQ1), nor are listed, blocked and couldn't-check options.

**Item ids.** Every option row and move card carries ``itemId``, ``report.pack.plan_item_id``:
the option id (``<option>/<variant>`` with a variant) or the move id, the id a build request and
a review are keyed on.

**Wording.** The report's summary and why: sections are the stored wording, which the report job
stored only after validation (Claude's) or as template text; a report without stored wording
gets template text from its stored pack. Re-rendering never calls the model (ADR-023 §10.5).
``modelId`` is the stored model only while a section shown is Claude's (``llm``), else null.

**Couldn't see and legend (PR 10b review).** Each "What we couldn't see" row of the report carries
its stable key (ADR-024 §11, the S4 ``CouldntSee.key``: never a wording variant such as
``scaling_settings_yet``), so the web finds the live row's "how to let us see more" by key. The
workloads over the profiling limit are counted from the stored plan (their
``profile_outdated_over_limit`` workloads). The legend is rows of label and name, so a name with
". " in it is still one name.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, NamedTuple

from pydantic import Field

from cloudoptics.costmap.deploy.draws import PROFILE_OUTDATED_OVER_LIMIT
from cloudoptics.costmap.deploy.replatform import couldnt_check_text
from cloudoptics.costmap.deploy.traffic import weeks_covered
from cloudoptics.costmap.deploy.tune import reason_text
from cloudoptics.costmap.deploy_couldnt_see import TEXT as COULDNT_TEXT
from cloudoptics.costmap.deploy_couldnt_see import over_limit_item
from cloudoptics.costmap.moves.catalogue import UNKNOWN_TEXT, load_moves, render_iac, wa_pages
from cloudoptics.costmap.moves.schema import Move
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.report.copy import (
    GATE_TEXT,
    NO_OTHER_WAYS,
    NOTHING_UNSEEN,
    RANGE12W_WHY,
    RANGE_LEGEND,
    REJECTED_LABEL,
    REJECTED_TEXT,
    SUMMARY,
    WHY,
    appendix_text,
    being_checked_lines,
    fmt_pct,
    how_it_runs_text,
    label_of,
    plain_labels,
    template_text,
    tune_text,
)
from cloudoptics.costmap.report.labels import LabelMap, marker, restore
from cloudoptics.costmap.report.pack import BEING_CHECKED, Pack
from cloudoptics.fx import shown as fx_shown
from cloudoptics.fx.book import ViewBasis
from cloudoptics.platform.api import ApiModel

__all__ = [
    "BreakEvenView",
    "MovesView",
    "OptionDetail",
    "OptionsView",
    "ReportView",
    "Stored",
    "break_even_view",
    "find_option",
    "gate_view",
    "hidden",
    "moves_view",
    "option_detail",
    "options_view",
    "report_view",
    "stored_pack",
]

Fix = Literal["update_access", "answer_q5", "answer_q6", "raise_limit", "day_rate"]
#: Where the customer clears a "couldn't check" or "blocked" reason (``DeployCouldntCheck.fix``).
FIX_OF: Mapping[str, Fix] = {
    "answer_q5": "answer_q5",
    "answer_q6": "answer_q6",
    "read_limit": "raise_limit",
    "scaling": "update_access",
    "not_set": "day_rate",
}
GATE_STATUS: Mapping[str, Literal["passed", "failed", "not_judged"]] = {
    "pass": "passed",
    "fail": "failed",
}


class RangeShown(ApiModel):
    """A range as its reader sees it (PRD v2 CUR AC7; review round 2, item 2): P10, P50 and P90
    at today's rate in the reader's currency and basis, each rounded once, half to even, to
    the currency's minor unit, then held so that P10 <= P50 <= P90. Decimal strings: the web
    lays them out and never converts or rounds. ``noRate``: no rate today, so USD."""

    currency: str
    p10: str
    p50: str
    p90: str
    estimated: bool
    rate: str | None
    rate_date: date | None
    basis: ViewBasis | None
    no_rate: bool


class RangeOut(ApiModel):
    """USD a month (or once): the draws' P10, P50 and P90. ``shown``: the same in the
    reader's currency, filled by the routes (``show_ranges``)."""

    p10: Decimal
    p50: Decimal
    p90: Decimal
    shown: RangeShown | None = None


def show_range(r: RangeOut, shower: fx_shown.Shower) -> RangeShown:
    low, mid, high = (shower.latest(v) for v in (r.p10, r.p50, r.p90))
    p50 = mid.amount
    return RangeShown(
        currency=mid.currency,
        p10=fx_shown.decimal_text(min(low.amount, p50)),
        p50=fx_shown.decimal_text(p50),
        p90=fx_shown.decimal_text(max(high.amount, p50)),
        estimated=mid.estimated,
        rate=mid.rate_text,
        rate_date=mid.rate_date,
        basis=mid.basis,
        no_rate=mid.no_rate,
    )


def show_ranges(value: Any, shower: fx_shown.Shower) -> None:
    """Fills ``shown`` on every range inside ``value`` (a view, in place), and each USD amount's
    ``…_shown`` twin (``list_month_usd`` -> ``list_month_shown``) at today's rate."""
    if isinstance(value, RangeOut):
        value.shown = show_range(value, shower)
    elif isinstance(value, ApiModel):
        fields = type(value).model_fields
        for name in fields:
            item = getattr(value, name)
            twin = name.removesuffix("_usd") + "_shown"
            if name.endswith("_usd") and twin in fields:
                if isinstance(item, Decimal):
                    setattr(value, twin, fx_shown.ShownMoney.of(shower.latest(item)))
            else:
                show_ranges(item, shower)
    elif isinstance(value, list | tuple):
        for item in value:
            show_ranges(item, shower)


def usd_shown(option: Mapping[str, Any]) -> dict[str, Any]:
    """A stored option for staff, who read USD: its ranges and monthly amounts also as the API
    rounds them (``shown``, ``…_shown``), so the staff screen only lays them out."""
    out = dict(option)
    for key in ("saving", "one_off"):
        found = _range(option.get(key))
        if found is not None:
            shown = show_range(found, fx_shown.USD_SHOWER)
            out[key] = {**option[key], "shown": shown.model_dump(mode="json")}
    for key in ("list_month_usd", "effective_month_usd"):
        usd = option.get(key)
        twin = key.removesuffix("_usd") + "_shown"
        out[twin] = (
            None
            if usd is None
            else fx_shown.ShownMoney.of(fx_shown.USD_SHOWER.latest(str(usd))).model_dump(
                mode="json"
            )
        )
    return out


class PaybackOut(ApiModel):
    p10: Decimal | None
    p50: Decimal | None
    p90: Decimal | None
    share_never: Decimal | None = None


class Gate(ApiModel):
    status: Literal["passed", "failed", "not_judged"]
    eps_pct: Decimal | None
    message: str


class PillarLine(ApiModel):
    pillar: str
    effect: Literal["better", "same", "worse"]
    reason: str


class WaId(ApiModel):
    id: str
    title: str
    url: str


class SourceLine(ApiModel):
    title: str
    url: str
    read_on: str


class MoveCard(ApiModel):
    item_id: str
    move_id: str
    title: str
    status: str
    reason: str | None
    fix: Fix | None
    saving: RangeOut | None
    one_off: RangeOut | None
    payback: PaybackOut | None
    effort_days: tuple[float, float, float] | None
    confidence: str | None
    pillars: list[PillarLine]
    wa_ids: list[WaId]
    steps: list[str]
    iac: str | None
    rollback: list[str]
    sources: list[SourceLine]
    before_you_move: list[str]
    done: bool
    requested: bool


class MovesWorkload(ApiModel):
    workload_id: str
    label: str
    moves: list[MoveCard]


class MovesTotals(ApiModel):
    tune_saving: RangeOut
    present_month_usd: Decimal
    present_month_shown: fx_shown.ShownMoney | None = None
    after_tune: RangeOut


class MovesView(ApiModel):
    report_id: str
    created_at: datetime
    gate: Gate
    workloads: list[MovesWorkload]
    totals: MovesTotals | None


class OptionRow(ApiModel):
    item_id: str
    option_id: str
    title: str
    move_id: str | None
    variant: str | None
    status: str
    review: Literal["pending", "approved", "rejected"] | None
    list_month_usd: Decimal | None
    effective_month_usd: Decimal | None
    list_month_shown: fx_shown.ShownMoney | None = None
    effective_month_shown: fx_shown.ShownMoney | None = None
    saving: RangeOut | None
    one_off: RangeOut | None
    payback: PaybackOut | None
    effort_days: tuple[float, float, float] | None
    confidence: str | None
    reason: str | None
    before_you_move: list[str]


class OptionsWorkload(ApiModel):
    workload_id: str
    label: str
    tuned_present_month_usd: Decimal | None
    tuned_present_month_shown: fx_shown.ShownMoney | None = None
    options: list[OptionRow]


class KnownLine(ApiModel):
    title: str
    why_not: str


class OptionsView(ApiModel):
    report_id: str
    gate: Gate
    workloads: list[OptionsWorkload]
    known: list[KnownLine]


class VetoLine(ApiModel):
    veto_id: str
    outcome: str
    reason: str


class Stranded(ApiModel):
    month_usd: Decimal
    total_usd: Decimal
    month_shown: fx_shown.ShownMoney | None = None
    total_shown: fx_shown.ShownMoney | None = None


class MigrationLine(ApiModel):
    effort_days: tuple[float, float, float]
    dual_run_days: tuple[float, float]


class OptionDetail(ApiModel):
    row: OptionRow
    move_id: str | None
    pillars: list[PillarLine]
    wa_ids: list[WaId]
    steps: list[str]
    iac: str | None
    rollback: list[str]
    sources: list[SourceLine]
    before_you_move: list[str]
    vetoes: list[VetoLine]
    stranded: Stranded | None
    migration: MigrationLine | None


class BreakEvenPoint(ApiModel):
    k: float
    present: RangeOut
    alt: RangeOut


class CrossingOut(ApiModel):
    k: float
    alt_cheaper_above: bool


class VetoedStretch(ApiModel):
    k_lo: float
    k_hi: float
    veto_id: str
    reason: str


class BreakEvenView(ApiModel):
    points: list[BreakEvenPoint]
    crossings: list[CrossingOut]
    always_cheaper: Literal["alt", "present"] | None
    vetoed: list[VetoedStretch]
    today: float
    #: The quietest and the busiest week of the last 12, as multiples of today's traffic
    #: (ADR-024 §4.5.1, PRD 3d-4); null under 28 days of readings or none worked out.
    range12w: tuple[float, float] | None = Field(alias="range12w")
    #: The whole weeks ``range12w`` covers, 4 to 12 (fewer than 12 for an application or
    #: front door younger than that, review S4); null with ``range12w``.
    range12w_weeks: int | None = Field(alias="range12wWeeks")
    #: Why ``range12w`` is null, in words (``RANGE12W_WHY``); null when it isn't, or when the
    #: report worked no range out (a report from before it did).
    range12w_why: str | None = Field(alias="range12wWhy")
    #: Traffic in six months at the profile's trend, as a multiple of today's; null unknown.
    trend6m: float | None = Field(alias="trend6m")


class ReportSections(ApiModel):
    summary: str
    how_it_runs: str
    tune: str
    other_ways: str
    couldnt_see: str
    appendix: str


class ReportCouldntSee(ApiModel):
    """One "What we couldn't see" row of the report: ``key`` is the row's stable key (ADR-024
    §11; the S4 ``CouldntSee.key`` the live screen uses), ``item`` the report's line."""

    key: str
    item: str


class LegendRow(ApiModel):
    """What a label stands for when real names are off: ``label`` ("web service 1") is
    ``name`` (the name the customer knows the part by)."""

    label: str
    name: str


class ReportView(ApiModel):
    report_id: str
    created_at: datetime
    sections: ReportSections
    #: Each wording section of the pack (``summary``, ``why:<P-id>``): ``llm`` (Claude's text,
    #: validated) or ``template``; the other sections are always template text.
    narrative_source: dict[str, Literal["template", "llm"]]
    model_id: str | None
    wording_note: str | None
    #: The ``sections.couldnt_see`` lines as rows, each with its stable key.
    couldnt_see: list[ReportCouldntSee]
    #: How to read a range.
    range_legend: str
    #: Each label and the name it stands for (empty when real names are on).
    legend: list[LegendRow]
    diagram_link: str | None


@dataclass(frozen=True)
class Stored:
    """The latest ready report as stored, and what the routes read beside it."""

    report_id: str
    created_at: datetime
    plan: Mapping[str, Any]
    #: (workload, option, variant) to the row's ``review`` (0074).
    reviews: Mapping[tuple[str, str, str], str | None]
    #: Workload id to its label on the screens.
    labels: Mapping[str, str]
    #: ``costmap_deploy_review`` as it is now (the gate fails closed: module docstring).
    review_on: bool = True


# --- helpers ------------------------------------------------------------------------------------


def _dec(value: object) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _range(value: object) -> RangeOut | None:
    if not isinstance(value, Mapping):
        return None
    return RangeOut(p10=Decimal(value["p10"]), p50=Decimal(value["p50"]), p90=Decimal(value["p90"]))


def _payback(value: object) -> PaybackOut | None:
    if not isinstance(value, Mapping):
        return None
    return PaybackOut(
        p10=_dec(value.get("p10")),
        p50=_dec(value.get("p50")),
        p90=_dec(value.get("p90")),
        share_never=_dec(value.get("share_never")),
    )


def _effort(value: object) -> tuple[float, float, float] | None:
    if not isinstance(value, Sequence) or isinstance(value, str) or len(value) != 3:
        return None
    lo, mode, hi = (float(v) for v in value)
    return (lo, mode, hi)


def _what(key: str) -> str:
    return key.split(":", 1)[1] if ":" in key else key


def _fix(key: str | None) -> Fix | None:
    return None if key is None else FIX_OF.get(_what(key))


def _move_reason(key: str | None) -> str | None:
    if not key:
        return None
    return reason_text(_what(key)) or None


def _option_reason(o: Mapping[str, Any]) -> str | None:
    """Why an option is listed, blocked or couldn't be checked or priced, in our words."""
    hits = [h for h in o.get("vetoes") or [] if isinstance(h, Mapping)]
    if o.get("status") == "blocked":
        blocked = next((h for h in hits if h.get("outcome") == "blocked"), None)
        if blocked is not None:
            return str(blocked.get("reason"))
    key = o.get("reason_key")
    if not key:
        return None
    if str(key).startswith("couldnt_check"):
        try:
            from cloudoptics.costmap.deploy.vetoes import VetoHit

            return couldnt_check_text(
                str(key),
                [
                    VetoHit(str(h["veto_id"]), h["outcome"], str(h["reason"]), None)
                    for h in hits
                    if "veto_id" in h
                ],
            )
        except KeyError:
            pass
    return reason_text(_what(str(key))) or None


def _pillars(move: Move | None) -> list[PillarLine]:
    if move is None:
        return []
    out: list[PillarLine] = []
    for p in move.pillars:
        score = p.score
        effect: Literal["better", "same", "worse"] = (
            "same" if score == "±" or score == 0 else "better" if int(score) > 0 else "worse"
        )
        name = p.pillar.replace("_", " ").capitalize()
        out.append(PillarLine(pillar=name, effect=effect, reason=p.reason))
    return out


def _wa(move: Move | None) -> list[WaId]:
    if move is None:
        return []
    pages = wa_pages()
    return [WaId(id=bp, title=pages[bp][0], url=pages[bp][1]) for bp in move.wa_bp if bp in pages]


def _sources(*groups: Sequence[Any]) -> list[SourceLine]:
    out: list[SourceLine] = []
    seen: set[tuple[str, str]] = set()
    for group in groups:
        for s in group:
            key = (str(s.url), s.quote)
            if key in seen:
                continue
            seen.add(key)
            out.append(SourceLine(title=s.quote, url=str(s.url), read_on=s.retrieved.isoformat()))
    return out


def _iac(move: Move | None) -> str | None:
    """The move's first IaC template as text. Its fields read facts the report doesn't store
    yet, so they show ``<couldn't check>`` (text only; nothing is applied, AC8)."""
    if move is None or not move.iac:
        return None
    return render_iac(move.iac[0].template, {})


def gated(o: Mapping[str, Any], review_on: bool) -> bool:
    """A recommended option the gate covers: it needed review when its report was made, or
    review is on now (module docstring)."""
    return o.get("status") == "recommended" and (review_on or bool(o.get("review_needed")))


def hidden(o: Mapping[str, Any], review: str | None, review_on: bool) -> bool:
    """The review gate (module docstring): a standing rejection whatever the setting, or gated
    and not approved under its current key. A row with no stored review is never approved."""
    return review == "rejected" or (gated(o, review_on) and review != "approved")


def _label(stored: Stored, workload_id: str) -> str:
    return stored.labels.get(workload_id, workload_id)


# --- views --------------------------------------------------------------------------------------


def gate_view(gate: Mapping[str, Any] | None) -> Gate:
    g = gate or {}
    raw = str(g.get("status") or "not_judged")
    eps = _dec(g.get("eps"))
    eps_pct = None if eps is None else (abs(eps) * 100).quantize(Decimal("0.1"))
    text = GATE_TEXT.get(raw, GATE_TEXT["not_judged"])
    if raw == "pass":
        text = text.format(eps=fmt_pct(abs(eps)) if eps is not None else "a few percent")
    return Gate(status=GATE_STATUS.get(raw, "not_judged"), eps_pct=eps_pct, message=text)


def _move_card(
    m: Mapping[str, Any], done: set[tuple[str, str]], requested: set[tuple[str, str]]
) -> MoveCard:
    move_id = str(m["move_id"])
    move = load_moves().moves.get(move_id)
    key = m.get("reason_key")
    w = str(m["workload_id"])
    return MoveCard(
        item_id=move_id,
        move_id=move_id,
        title=move.title if move is not None else move_id,
        status=str(m["status"]),
        reason=_move_reason(key),
        fix=_fix(key) if m.get("status") in ("couldnt_check", "blocked") else None,
        saving=_range(m.get("saving")),
        one_off=_range(m.get("one_off")),
        payback=_payback(m.get("payback")),
        effort_days=_effort(m.get("effort_days")),
        confidence=m.get("confidence"),
        pillars=_pillars(move),
        wa_ids=_wa(move),
        steps=list(move.steps) if move is not None else [],
        iac=_iac(move),
        rollback=[move.rollback] if move is not None else [],
        sources=_sources(move.sources) if move is not None else [],
        before_you_move=[str(x) for x in m.get("before_you_move") or []],
        done=(w, move_id) in done,
        requested=(w, move_id) in requested,
    )


def moves_view(
    stored: Stored, done: set[tuple[str, str]], requested: set[tuple[str, str]]
) -> MovesView:
    plan = stored.plan
    workloads = [
        MovesWorkload(
            workload_id=str(wp["workload_id"]),
            label=_label(stored, str(wp["workload_id"])),
            moves=[_move_card(m, done, requested) for m in wp.get("tune") or []],
        )
        for wp in plan.get("workloads") or []
    ]
    saving, after = _range(plan.get("tune_saving_total")), _range(plan.get("after_tune_total"))
    present = _dec(plan.get("present_month_usd"))
    totals = (
        MovesTotals(tune_saving=saving, present_month_usd=present, after_tune=after)
        if saving is not None and after is not None and present is not None
        else None
    )
    return MovesView(
        report_id=stored.report_id,
        created_at=stored.created_at,
        gate=gate_view(plan.get("gate")),
        workloads=workloads,
        totals=totals,
    )


def item_id_of(o: Mapping[str, Any]) -> str:
    """``report.pack.plan_item_id`` of a stored option."""
    variant = str(o.get("variant") or "")
    return f"{o['option_id']}/{variant}" if variant else str(o["option_id"])


def _option_row(o: Mapping[str, Any], stored: Stored) -> OptionRow:
    key = (str(o["workload_id"]), str(o["option_id"]), str(o.get("variant") or ""))
    review = stored.reviews.get(key)
    option = load_catalogue().options.get(str(o["option_id"]))
    title = option.title if option is not None else str(o["option_id"])
    base = {
        "item_id": item_id_of(o),
        "option_id": str(o["option_id"]),
        "title": title,
        "move_id": o.get("move_id"),
        "variant": o.get("variant") or None,
        "status": str(o["status"]),
    }
    if hidden(o, review, stored.review_on):
        refused = review == "rejected"
        return OptionRow(
            **base,
            review="rejected" if refused else "pending",
            list_month_usd=None,
            effective_month_usd=None,
            saving=None,
            one_off=None,
            payback=None,
            effort_days=None,
            confidence=None,
            reason=REJECTED_LABEL if refused else None,
            before_you_move=[],
        )
    return OptionRow(
        **base,
        review="approved" if gated(o, stored.review_on) else None,
        list_month_usd=_dec(o.get("list_month_usd")),
        effective_month_usd=_dec(o.get("effective_month_usd")),
        saving=_range(o.get("saving")),
        one_off=_range(o.get("one_off")),
        payback=_payback(o.get("payback")),
        effort_days=_effort(o.get("effort_days")),
        confidence=o.get("confidence"),
        reason=_option_reason(o),
        before_you_move=[str(x) for x in o.get("before_you_move") or []],
    )


def options_view(stored: Stored) -> OptionsView:
    plan = stored.plan
    workloads = [
        OptionsWorkload(
            workload_id=str(wp["workload_id"]),
            label=_label(stored, str(wp["workload_id"])),
            tuned_present_month_usd=_dec(wp.get("tuned_present_month_usd")),
            options=[_option_row(o, stored) for o in wp.get("options") or []],
        )
        for wp in plan.get("workloads") or []
    ]
    known = [
        KnownLine(title=k.title, why_not=k.why_not)
        for k in sorted(load_catalogue().known.values(), key=lambda k: k.title)
    ]
    return OptionsView(
        report_id=stored.report_id,
        gate=gate_view(plan.get("gate")),
        workloads=workloads,
        known=known,
    )


def find_option(
    stored: Stored, workload_id: str, option_id: str, variant: str | None
) -> Mapping[str, Any] | None:
    """The workload's option of the report: the given variant, or without one the first of the
    plan's order. None when the workload or the option isn't in the report."""
    for wp in stored.plan.get("workloads") or []:
        if wp.get("workload_id") != workload_id:
            continue
        for o in wp.get("options") or []:
            if o.get("option_id") != option_id:
                continue
            if variant is None or (o.get("variant") or "") == variant:
                found: Mapping[str, Any] = o
                return found
    return None


def is_hidden(stored: Stored, o: Mapping[str, Any]) -> bool:
    key = (str(o["workload_id"]), str(o["option_id"]), str(o.get("variant") or ""))
    return hidden(o, stored.reviews.get(key), stored.review_on)


def option_detail(stored: Stored, o: Mapping[str, Any]) -> OptionDetail:
    """An option shown in full (the caller answers 404 for a hidden one)."""
    row = _option_row(o, stored)
    move = load_moves().moves.get(str(o.get("move_id") or ""))
    option = load_catalogue().options.get(str(o["option_id"]))
    vetoes = [
        VetoLine(veto_id=str(h["veto_id"]), outcome=str(h["outcome"]), reason=str(h["reason"]))
        for h in o.get("vetoes") or []
        if isinstance(h, Mapping) and "veto_id" in h
    ]
    effort = _effort(o.get("effort_days"))
    dual = move.dual_run_days if move is not None else None
    migration = (
        MigrationLine(effort_days=effort, dual_run_days=(float(dual[0]), float(dual[1])))
        if effort is not None and dual is not None
        else None
    )
    return OptionDetail(
        row=row,
        move_id=o.get("move_id"),
        pillars=_pillars(move),
        wa_ids=_wa(move),
        steps=list(move.steps) if move is not None else [],
        iac=_iac(move),
        rollback=[move.rollback] if move is not None else [],
        sources=_sources(
            move.sources if move is not None else [], option.sources if option else []
        ),
        before_you_move=row.before_you_move,
        vetoes=vetoes,
        stranded=None,
        migration=migration,
    )


def _figure(value: object) -> float:
    """A stored range end to 3 significant figures: everything the page shows (1 decimal from
    1, 2 below), and a tiny non-zero level stays non-zero (review N5)."""
    return float(f"{float(str(value)):.3g}")


class Range12w(NamedTuple):
    """The break-even view's traffic range: ``span`` (lo, hi) as multiples of today's traffic
    over ``weeks`` whole weeks, else ``None`` with ``why`` in words."""

    span: tuple[float, float] | None
    weeks: int | None
    why: str | None


def traffic_range12w(stored: Stored, workload_id: str) -> Range12w:
    """The workload's 12-week traffic range as the report stored it (``WorkloadPlan.
    traffic_range``, ADR-024 §4.5.1): ``(lo, hi)`` as multiples of today's traffic over the
    whole weeks from its first whole day read (``traffic.weeks_covered``), else ``None`` with
    why in words (``RANGE12W_WHY`` by its ``reason``; ``None`` when the report worked out none,
    or stored no first day read, so what the range covers can't be said)."""
    for wp in stored.plan.get("workloads") or []:
        if str(wp.get("workload_id")) != workload_id:
            continue
        r = wp.get("traffic_range")
        if not isinstance(r, Mapping):
            break
        if r.get("lo") is None or r.get("hi") is None:
            return Range12w(None, None, RANGE12W_WHY.get(str(r.get("reason"))))
        if r.get("from_day") is None or r.get("last_day") is None:
            break
        weeks = weeks_covered(
            date.fromisoformat(str(r["from_day"])), date.fromisoformat(str(r["last_day"]))
        )
        return Range12w((_figure(r["lo"]), _figure(r["hi"])), weeks, None)
    return Range12w(None, None, None)


def break_even_view(
    o: Mapping[str, Any],
    trend_month_pct: float | None,
    range12w: Range12w | None = None,
) -> BreakEvenView:
    """The cost against traffic of the present and the option (ADR-024 §4.5): the P10-P90
    bands, where they cross, the stretches a veto blocks, today (k = 1), the last 12 weeks'
    traffic range (``traffic_range12w``) and the trend carried six months on."""
    b = o.get("break_even") if isinstance(o.get("break_even"), Mapping) else {}
    assert isinstance(b, Mapping)
    vetoes = load_catalogue().vetoes
    points = []
    for point in b.get("curve") or []:
        k, present, alt = point
        p, a = _range(present), _range(alt)
        if p is not None and a is not None:
            points.append(BreakEvenPoint(k=float(k), present=p, alt=a))
    stretches = []
    for s in b.get("vetoed") or []:
        veto = vetoes.get(str(s["veto_id"]))
        stretches.append(
            VetoedStretch(
                k_lo=float(s["k_lo"]),
                k_hi=float(s["k_hi"]),
                veto_id=str(s["veto_id"]),
                reason=veto.reason if veto is not None else str(s.get("before_you_move") or ""),
            )
        )
    trend = None if trend_month_pct is None else max(0.0, 1 + 6 * float(trend_month_pct))
    return BreakEvenView(
        points=points,
        crossings=[
            CrossingOut(k=float(c["k"]), alt_cheaper_above=bool(c["alt_cheaper_above"]))
            for c in b.get("crossings") or []
        ],
        always_cheaper=b.get("always_cheaper"),
        vetoed=stretches,
        today=1.0,
        range12w=range12w.span if range12w else None,
        range12w_weeks=range12w.weeks if range12w else None,
        range12w_why=range12w.why if range12w else None,
        trend6m=None if trend is None else round(trend, 3),
    )


# --- the report ---------------------------------------------------------------------------------


def stored_pack(
    raw: Mapping[str, Any] | None, legend: Sequence[Sequence[str]] | None, real_names: bool
) -> Pack | None:
    """The customer pack as stored (``map_report.pack``) with its label legend (0074)."""
    if not isinstance(raw, Mapping):
        return None
    pairs = tuple((str(p[0]), str(p[1])) for p in legend or [])
    if not pairs:
        pairs = tuple((str(label), "") for label in raw.get("labels") or [])
    labels = LabelMap(by_id={rid: label for label, rid in pairs if rid}, legend=pairs)
    return Pack(
        facts=dict(raw.get("facts") or {}),
        items=dict(raw.get("items") or {}),
        sections=tuple(raw.get("sections") or ()),
        labels=labels,
        real_names=real_names,
    )


def gate_pack(pack: Pack, stored: Stored) -> tuple[Pack, bool]:
    """The stored pack under the gate as it reads now (module docstring): an option the gate
    hides now but the pack shows (review turned on after the report was made) becomes an item
    being checked, a rejected one leaves the pack, and either loses its why: section and its
    break-even fact. Also says whether anything changed (any stored section may then quote what
    is hidden now)."""
    items = dict(pack.items)
    sections = list(pack.sections)
    facts = dict(pack.facts)
    changed = False
    for wp in stored.plan.get("workloads") or []:
        workload = str(wp.get("workload_id"))
        label = pack.labels.by_id.get(workload)
        for o in wp.get("options") or []:
            if not is_hidden(stored, o):
                continue
            refused = (
                stored.reviews.get((workload, str(o["option_id"]), str(o.get("variant") or "")))
                == "rejected"
            )
            item = item_id_of(o)
            for pid, raw in list(items.items()):
                if not isinstance(raw, Mapping) or raw.get("item_id") != item:
                    continue
                if label is not None and label_of(pid, pack) != label:
                    continue  # another part's item (a report without a legend hides them all)
                if refused:
                    del items[pid]
                    changed = True
                elif raw.get("status") != BEING_CHECKED:
                    items[pid] = {"item_id": item, "status": BEING_CHECKED}
                    changed = True
                if f"{WHY}{pid}" in sections:
                    sections.remove(f"{WHY}{pid}")
                    changed = True
                facts.pop(f"F-breakeven-{pid.removeprefix('P-')}", None)
    if not changed:
        return pack, False
    return (
        Pack(
            facts=facts,
            items=items,
            sections=tuple(sections),
            labels=pack.labels,
            real_names=pack.real_names,
        ),
        True,
    )


def rejected_lines(stored: Stored, pack: Pack | None, names: Mapping[str, str]) -> list[str]:
    """One line for each recommendation Cloudboosta's rejection stands on: named, no number."""
    out: list[str] = []
    for wp in stored.plan.get("workloads") or []:
        workload = str(wp.get("workload_id"))
        for o in wp.get("options") or []:
            key = (workload, str(o["option_id"]), str(o.get("variant") or ""))
            if not is_hidden(stored, o) or stored.reviews.get(key) != "rejected":
                continue
            option = load_catalogue().options.get(str(o["option_id"]))
            title = option.title if option is not None else str(o["option_id"])
            label = pack.labels.by_id.get(workload) if pack is not None else None
            if pack is not None and label is not None:
                out.append(
                    _shown(REJECTED_TEXT.format(label=marker(label), title=title), pack, names)
                )
            else:
                out.append(REJECTED_TEXT.format(label=_label(stored, workload), title=title))
    return out


def _shown(text: str, pack: Pack, names: Mapping[str, str]) -> str:
    """Template text as shown: real names when the workspace allowed them, else labels."""
    if pack.real_names:
        return restore(text, pack.labels, names)
    return plain_labels(text, pack)


def report_view(
    *,
    stored: Stored,
    pack: Pack | None,
    narrative: Mapping[str, str] | None,
    narrative_source: Mapping[str, str] | None,
    model_id: str | None,
    wording_note: str | None,
    names: Mapping[str, str],
) -> ReportView:
    """The report's sections (module docstring): the stored wording for the summary and the
    why: sections, template text for the rest; never a model call. What the gate hides now is
    left out (``gate_pack``); when that changed the pack, every section is template text from
    the gated pack, since any stored one may quote it (#192 follow-up). ``model_id`` only while
    a section is Claude's."""
    plan = stored.plan
    wording = dict(narrative or {})
    source = dict(narrative_source or {})
    if pack is not None:
        pack, regated = gate_pack(pack, stored)
        if regated:
            wording = {}

    def section(sid: str) -> tuple[str, Literal["template", "llm"]]:
        if sid in wording:
            return wording[sid], "llm" if source.get(sid) == "llm" else "template"
        if pack is None:
            return "", "template"
        try:
            return _shown(template_text(sid, pack), pack, names), "template"
        except KeyError:
            return "", "template"

    sources: dict[str, Literal["template", "llm"]] = {}
    summary, sources[SUMMARY] = section(SUMMARY)
    other: list[str] = []
    whys = [s for s in (pack.sections if pack is not None else ()) if s.startswith(WHY)]
    for sid in whys:
        text, sources[sid] = section(sid)
        if text:
            other.append(text)
    if pack is not None:
        other += [_shown(line, pack, names) for line in being_checked_lines(pack)]
    other += rejected_lines(stored, pack, names)
    couldnt = couldnt_rows(plan)
    legend: list[LegendRow] = []
    if pack is not None and not pack.real_names:
        legend = [
            LegendRow(label=label, name=names[rid])
            for label, rid in pack.labels.legend
            if rid and rid in names
        ]
    return ReportView(
        report_id=stored.report_id,
        created_at=stored.created_at,
        sections=ReportSections(
            summary=summary,
            how_it_runs=_shown(how_it_runs_text(pack), pack, names) if pack is not None else "",
            tune=_shown(tune_text(pack), pack, names) if pack is not None else "",
            other_ways="\n\n".join(other) if other else NO_OTHER_WAYS,
            couldnt_see="\n".join(r.item for r in couldnt) if couldnt else NOTHING_UNSEEN,
            appendix=appendix_text(pack) if pack is not None else "",
        ),
        narrative_source=sources,
        model_id=model_id if "llm" in sources.values() else None,
        wording_note=wording_note,
        couldnt_see=couldnt,
        range_legend=RANGE_LEGEND,
        legend=legend,
        diagram_link=None,
    )


def couldnt_rows(plan: Mapping[str, Any]) -> list[ReportCouldntSee]:
    """The plan's "What we couldn't see" keys as the report's rows, in the stored order. The
    over-limit row counts the plan's over-limit workloads (the facts counted the same
    ``map_workload.over_limit`` rows); a row still needing a number it can't have is left out."""
    over = sum(
        1
        for wp in plan.get("workloads") or []
        if wp.get("reason_key") == PROFILE_OUTDATED_OVER_LIMIT
    )
    rows: list[ReportCouldntSee] = []
    for k in plan.get("couldnt_see") or []:
        if k not in COULDNT_TEXT:
            continue
        item = COULDNT_TEXT[k][0]
        if k == "workloads_over_limit":
            if over == 0:
                continue
            item = over_limit_item(over)
        if "{" in item:
            continue
        rows.append(ReportCouldntSee(key=str(k), item=item))
    return rows


#: What a move's IaC field shows for a fact the report doesn't store (``render_iac``).
IAC_UNKNOWN = UNKNOWN_TEXT
