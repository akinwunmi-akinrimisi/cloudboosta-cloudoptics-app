"""Analysis run for one tenant: rules over the inventory and the bill, scored and stored
(docs/09 §3.3).

Scoring follows PRD FR-REC-03/04: risk points add up to a score (Low < 35, Medium 35-65,
High > 65); priority = monthly savings x confidence x risk x effort weights. Several
candidates for one resource are deduplicated (FR-REC-06): the highest priority is the
primary and the rest point at it with ``primary_of`` (an alternative, not extra savings).

Rows are keyed by a fingerprint (provider, rule, account, region, resource; the provider
prefix since migration 0043, ADR-018), so a re-run updates a
recommendation in place and keeps its status. After each run the verification
(``recommendations.verification``) checks the rows the run did not produce and the ones
marked done: verified, not verified or resolved outside Cloudoptics. A resolved one that
comes back is reopened.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.analysis import registry
from cloudoptics.analysis.billing import load_billing, newest_bill_days
from cloudoptics.analysis.pricing import load_price_book
from cloudoptics.analysis.registry import engine_rules, rule_versions
from cloudoptics.analysis.rules import (
    Candidate,
    Context,
    Resource,
    console_url,
    parse_time,
)
from cloudoptics.analysis.schedule import TEMPLATE_PATH
from cloudoptics.analysis.settings import RuleSettings, load_rule_settings
from cloudoptics.analytics import funnel
from cloudoptics.metrics.puller import load_usage
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings
from cloudoptics.recommendations.verification import (
    NEWEST_RUN,
    lock_workspace,
    settings_fingerprint,
    verify,
)

CONFIDENCE_WEIGHT = {"high": 1.0, "medium": 0.7, "low": 0.4}
RISK_WEIGHT = {"low": 1.0, "medium": 0.6, "high": 0.3}
EFFORT_WEIGHT = {"S": 1.0, "M": 0.8, "L": 0.6}
OPEN = ("new", "assigned", "in_progress")
REOPENABLE = ("resolved_externally", "expired")


def risk_level(score: int) -> str:
    if score > 65:
        return "high"
    return "medium" if score >= 35 else "low"


@dataclass
class Scored:
    candidate: Candidate
    risk_score: int
    risk_level: str
    priority: float

    @property
    def fingerprint(self) -> str:
        r = self.candidate.resource
        return f"{r.provider}:{self.candidate.rule_id}:{r.account_id}:{r.region_id}:{r.resource_id}"


def score(c: Candidate) -> Scored:
    points = min(100, sum(int(f["points"]) for f in c.risk_factors))
    level = risk_level(points)
    priority = (
        max(0.0, c.savings)
        * CONFIDENCE_WEIGHT[c.confidence]
        * RISK_WEIGHT[level]
        * EFFORT_WEIGHT[c.effort]
    )
    return Scored(c, points, level, round(priority, 6))


async def _load(session: AsyncSession) -> list[Resource]:
    rows = await session.execute(
        text(
            "SELECT id, provider, provider_account_id, region_id, resource_type, resource_id, "
            "name, state, config, tags, state_since, first_seen_at, arn FROM resource "
            "WHERE deleted_at IS NULL"
        )
    )
    return [
        Resource(
            id=r.id,
            account_id=r.provider_account_id.strip(),
            region_id=r.region_id,
            resource_type=r.resource_type,
            resource_id=r.resource_id,
            name=r.name,
            state=r.state,
            config=r.config or {},
            tags=r.tags or {},
            state_since=r.state_since,
            first_seen_at=r.first_seen_at,
            arn=r.arn,
            provider=r.provider,
        )
        for r in rows
    ]


def build_context(resources: list[Resource], ctx: Context) -> Context:
    for r in resources:
        key = (r.account_id, r.region_id)
        ctx.inventory[(r.account_id, r.region_id, r.resource_type, r.resource_id)] = r
        if r.arn:
            ctx.inventory[(r.account_id, r.region_id, r.resource_type, r.arn)] = r
        if r.resource_type == "ebs_volume":
            ctx.live_volumes.add((r.account_id, r.region_id, r.resource_id))
            ctx.volumes[(r.account_id, r.region_id, r.resource_id)] = r
        elif r.resource_type == "ec2_instance":
            ctx.instances.setdefault(key, {})[r.resource_id] = r
        elif r.resource_type == "ebs_snapshot" and r.state == "completed":
            volume = r.config.get("volumeId")
            started = parse_time(r.config.get("startTime"))
            if volume and started:
                per_region = ctx.snapshots.setdefault(key, {})
                if volume not in per_region or per_region[volume] < started:
                    per_region[volume] = started
    return ctx


def evaluate(ctx: Context, resources: list[Resource]) -> list[Scored]:
    """Run every rule the tenant has on, over the resources it has not tagged to ignore.

    Each rule sees its own provider's resources only (analysis/registry.py)."""
    build_context(resources, ctx)
    considered: dict[str, list[Resource]] = defaultdict(list)
    for r in resources:
        if not ctx.settings.ignores(r.tags):
            considered[r.provider].append(r)
    return [
        score(c)
        for spec in engine_rules()
        if spec.evaluate is not None
        for c in spec.evaluate(ctx, considered[spec.provider])
        if c.rule_id not in ctx.settings.disabled_rules
    ]


def _fix(c: Candidate) -> dict[str, Any]:
    """The rule's fix plus the console route (link and clicks), shown first in the app."""
    url = console_url(c.resource)
    if url is None:
        return c.fix
    return {**c.fix, "console": {"url": url, "steps": c.console_steps}}


class UnregisteredRuleError(LookupError):
    """A candidate carries a rule ID the registry does not know: it has no version."""


def _row(
    s: Scored,
    generation: int,
    versions: dict[str, int] | None = None,
    *,
    settings: RuleSettings | None = None,
) -> dict[str, Any]:
    """The stored row; its ``rule_version`` is the registry's, the version of the rule that
    found it this run, and its ``settings_fingerprint`` that of the workspace settings the
    rule read to find it (``settings``; none given, none stored). Verification reads both
    (``recommendations.verification``)."""
    c = s.candidate
    versions = rule_versions() if versions is None else versions
    if c.rule_id not in versions:
        raise UnregisteredRuleError(c.rule_id)
    return {
        "fingerprint": s.fingerprint,
        "type": c.type,
        "rule_id": c.rule_id,
        "rule_version": versions[c.rule_id],
        "settings_fingerprint": (
            None if settings is None else settings_fingerprint(c.rule_id, settings)
        ),
        "rule_config": json.dumps(c.rule_config),
        "generation": generation,
        "resource_ref": (
            None if c.resource.virtual or not c.resource.in_inventory else c.resource.id
        ),
        "provider": c.resource.provider,
        "account_id": c.resource.account_id,
        "region_id": c.resource.region_id,
        "resource_id": c.resource.resource_id,
        "title": c.title,
        "current_config": json.dumps(c.current_config, default=str),
        "recommended_config": json.dumps(c.recommended_config, default=str),
        "cost_now": round(c.cost_now, 6),
        "cost_after": round(c.cost_after, 6),
        "basis": c.basis,
        "effort": c.effort,
        "reversibility": c.reversibility,
        "restart": c.restart_required,
        "risk_score": s.risk_score,
        "risk_level": s.risk_level,
        "risk_factors": json.dumps(c.risk_factors),
        "confidence": c.confidence,
        "confidence_notes": json.dumps(c.confidence_notes),
        "priority": s.priority,
        "evidence": json.dumps(c.evidence, default=str),
        "fix": json.dumps(_fix(c)),
    }


# A row found again after it expired or was resolved opens again, and forgets its earlier
# mark, check and saving, as a reopen by hand does (``recommendations.routes.SET_STATUS``,
# the same columns: ``test_rule_changes``): a later close is dated, and its saving measured,
# from its own days (review of #269, round 2: S-r1-2). Each row found is stamped with the
# fingerprint of the settings it was found under (SETTINGS-FINGERPRINT).
UPSERT = text(
    "INSERT INTO recommendation (id, tenant_id, fingerprint, type, rule_id, rule_version, "
    "rule_config, generation_id, resource_ref, provider, provider_account_id, region_id, "
    "resource_id, title, "
    "current_config, recommended_config, cost_now_usd_month, cost_after_usd_month, "
    "savings_basis, effort, reversibility, restart_required, risk_score, risk_level, "
    "risk_factors, confidence, confidence_notes, priority_score, evidence, fix, "
    "engine_version, settings_fingerprint) VALUES (:id, :t, :fingerprint, :type, :rule_id, "
    ":rule_version, "
    "CAST(:rule_config AS jsonb), :generation, :resource_ref, :provider, :account_id, :region_id, "
    ":resource_id, :title, CAST(:current_config AS jsonb), CAST(:recommended_config AS jsonb), "
    ":cost_now, :cost_after, :basis, :effort, :reversibility, :restart, :risk_score, "
    ":risk_level, CAST(:risk_factors AS jsonb), :confidence, CAST(:confidence_notes AS jsonb), "
    ":priority, CAST(:evidence AS jsonb), CAST(:fix AS jsonb), :engine, :settings_fingerprint) "
    "ON CONFLICT (tenant_id, fingerprint) DO UPDATE SET type = EXCLUDED.type, "
    "rule_version = EXCLUDED.rule_version, rule_config = EXCLUDED.rule_config, "
    "generation_id = EXCLUDED.generation_id, resource_ref = EXCLUDED.resource_ref, "
    "title = EXCLUDED.title, current_config = EXCLUDED.current_config, "
    "recommended_config = EXCLUDED.recommended_config, "
    "cost_now_usd_month = EXCLUDED.cost_now_usd_month, "
    "cost_after_usd_month = EXCLUDED.cost_after_usd_month, "
    "savings_basis = EXCLUDED.savings_basis, effort = EXCLUDED.effort, "
    "reversibility = EXCLUDED.reversibility, restart_required = EXCLUDED.restart_required, "
    "risk_score = EXCLUDED.risk_score, risk_level = EXCLUDED.risk_level, "
    "risk_factors = EXCLUDED.risk_factors, confidence = EXCLUDED.confidence, "
    "confidence_notes = EXCLUDED.confidence_notes, priority_score = EXCLUDED.priority_score, "
    "evidence = EXCLUDED.evidence, fix = EXCLUDED.fix, engine_version = EXCLUDED.engine_version, "
    "settings_fingerprint = EXCLUDED.settings_fingerprint, "
    "last_evaluated_at = now(), status = CASE WHEN recommendation.status IN "
    "('resolved_externally', 'expired') THEN 'new' ELSE recommendation.status END, "
    "done_at = CASE WHEN recommendation.status IN ('resolved_externally', 'expired') "
    "THEN NULL ELSE recommendation.done_at END, "
    "baseline = CASE WHEN recommendation.status IN ('resolved_externally', 'expired') "
    "THEN NULL ELSE recommendation.baseline END, "
    "verification = CASE WHEN recommendation.status IN ('resolved_externally', 'expired') "
    "THEN NULL ELSE recommendation.verification END, "
    "verified_at = CASE WHEN recommendation.status IN ('resolved_externally', 'expired') "
    "THEN NULL ELSE recommendation.verified_at END, "
    "changed_at = CASE WHEN recommendation.status IN ('resolved_externally', 'expired') "
    "THEN NULL ELSE recommendation.changed_at END, "
    "realised_savings_usd_month = CASE WHEN recommendation.status IN ('resolved_externally', "
    "'expired') THEN NULL ELSE recommendation.realised_savings_usd_month END, "
    "realised_basis = CASE WHEN recommendation.status IN ('resolved_externally', 'expired') "
    "THEN NULL ELSE recommendation.realised_basis END, "
    "realised_at = CASE WHEN recommendation.status IN ('resolved_externally', 'expired') "
    "THEN NULL ELSE recommendation.realised_at END "
    "RETURNING id"
)


async def store(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    scored: list[Scored],
    generation: int,
    *,
    settings: RuleSettings,
) -> dict[str, int]:
    """Store the rows found, under ``settings``: the workspace settings the run read."""
    ids: dict[str, uuid.UUID] = {}
    versions = rule_versions()
    for s in scored:
        params = {
            **_row(s, generation, versions, settings=settings),
            "id": uuid7(),
            "t": tenant_id,
            "engine": registry.ENGINE_VERSION,
        }
        ids[s.fingerprint] = (await session.execute(UPSERT, params)).scalar_one()

    by_resource: dict[uuid.UUID, list[Scored]] = defaultdict(list)
    for s in scored:
        by_resource[s.candidate.resource.id].append(s)
    for group in by_resource.values():
        group.sort(key=lambda s: s.priority, reverse=True)
        primary = ids[group[0].fingerprint]
        await session.execute(
            text("UPDATE recommendation SET primary_of = NULL WHERE id = :p"), {"p": primary}
        )
        if len(group) > 1:
            await session.execute(
                text("UPDATE recommendation SET primary_of = :p WHERE id = ANY(:ids)"),
                {"p": primary, "ids": [ids[s.fingerprint] for s in group[1:]]},
            )

    if scored:
        await funnel.emit(session, "first_recommendation", tenant_id=tenant_id)
    return {"recommendations": len(scored)}


async def run_analysis(
    tenant_id: uuid.UUID, now: datetime | None = None, settings: RuleSettings | None = None
) -> dict[str, int]:
    """Evaluate every rule for one tenant and store the results."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        # First, before any other lock: one run or verification of this workspace at a time,
        # even a stalled job queued again while its worker still runs (review of #269, round 3
        # re-verify: n-r3-1). The newest run read below is then the last one committed.
        await lock_workspace(session, tenant_id)
        resources = await _load(session)
        tz = await session.execute(
            text("SELECT time_zone FROM tenant WHERE id = :t"), {"t": tenant_id}
        )
        app = get_settings()
        # Each account's newest bill day: the window of every rule from the bill ends there.
        bill_ends = await newest_bill_days(session)
        ctx = Context(
            now=now or datetime.now(UTC),
            prices=await load_price_book(session),
            usage=await load_usage(session),
            billing=await load_billing(session, bill_ends),
            bill_ends=bill_ends,
            settings=settings or await load_rule_settings(session),
            time_zone=tz.scalar_one_or_none() or "UTC",
            # The scheduler stack R7 offers: a download, and quick-create once it is in S3.
            scheduler_template_url=f"{app.cfn_template_download_base}/{TEMPLATE_PATH}",
            scheduler_quick_create_template_url=(
                app.cfn_billing_template_url.rsplit("/", 1)[0] + "/cloudoptics-scheduler.yaml"
                if app.cfn_quick_create_enabled
                else None
            ),
        )
        # CPU-bound (and runs the tenant's pattern): off the event loop, so the worker's
        # other jobs keep running.
        scored = await asyncio.to_thread(evaluate, ctx, resources)
        # R8 is payer-wide (no resource): sized from the bills, after the open R4-R7 savings.
        from cloudoptics.commitments.service import R8_RULE, r8_candidates

        if R8_RULE not in ctx.settings.disabled_rules:
            scored += [score(c) for c in await r8_candidates(session, ctx.now)]
        # Above the newest run stored, whatever this worker's clock says: a later run always
        # has the higher generation, which the daily check relies on (review of #269, round 3:
        # S-r2-1). Read under the workspace's lock (above), so no other run of this workspace
        # has read it and not yet committed.
        newest = (await session.execute(NEWEST_RUN, {"t": tenant_id})).scalar()
        generation = max(int(time.time() * 1000), (newest or 0) + 1)
        result = await store(session, tenant_id, scored, generation, settings=ctx.settings)
        # Rows this run did not produce are checked: fixed, gone or changed elsewhere.
        checked = await verify(
            session,
            tenant_id,
            datetime.now(UTC),
            generation=generation,
            settings=ctx.settings,
            bill_ends=bill_ends,
        )
        return {**result, **checked}
