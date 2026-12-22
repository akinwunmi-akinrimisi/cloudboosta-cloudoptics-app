"""Judge (a2): compare the T25 staging round trip with its bill (ADR-024 §8; plan Task 39 PR 12b-2).

The owner runs this after the bills for the run settle (about 13-15 Jan 2027 plus the CUR lag;
``infra/roundtrip/README.md`` step 8), from ``apps/api`` with the API's database settings::

    uv run python scripts/roundtrip_judge.py --connection <staging connection id> \\
        --from 2027-01-04 --to 2027-01-11 [--workload <A's workload id>] [--dry-run]

``--from`` and ``--to`` are the deploy day and the teardown day; the comparison covers the whole
UTC days between them (``roundtrip.judged_days``). It:

1. reads the run's tagged bill lines (``cost_resource_daily`` joined to ``tag_set``) per day over
   those days and stops on any usage type of A that X16 neither counts nor excludes, and unless
   every judged day is billed for A at or above its minimum (``roundtrip.check_coverage``). B's
   and C's own lines get the same checks (and commitment cover, Region, task shape) in step 3,
   where a failure is that pair's no verdict only (#179 follow-up F1);
2. profiles deployment A (the Auto Scaling group tagged ``cloudoptics:deployment=asg``) exactly as
   a report does (``deploy_jobs.assemble``: profile, calibration, present configuration, Price
   List cache) and checks A's simulated present against A's billed compute over the same days
   (the ±5% gate, ``gate.judge_workload``); its ε widens the prediction as in a report. A that
   fails its own check stops the judge: a prediction from a present that doesn't match its bill
   tests nothing;
3. predicts B (Lambda) and C (Fargate) with the simulator over the same hours and compares each
   with its billed compute list cost (``roundtrip.compare``), after checking that the billed
   quantities priced at our rates give the billed list cost within 1% and that B billed A's
   requests within 2% and C a vCPU-hour count its task bounds allow (``check_prices``,
   ``check_quantities``); a failed check is no verdict for that pair only (#179 verify N3): the
   other pair is still judged, and the reason is printed and recorded on the rows written
   (``no_verdict``);
4. writes one ``map_judge_run`` row per judged pair (``kind = 'roundtrip'``, under the staging
   connection's workspace) unless ``--dry-run``. Exit 0 when a row was judged; 2 when nothing
   was (a check of the whole run failed, every deployed pair had no verdict, or no pair had
   billed compute at all).

**Read-only towards AWS.** It makes no AWS call: every input is a table Cloudoptics already
loaded (the bill, the map, the profile, the Price List cache). Its only write is the judge rows.
Nothing it prints is customer text.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import costs, deploy_jobs
from cloudoptics.costmap.deploy import roundtrip as rt
from cloudoptics.costmap.deploy.draws import shared_draws
from cloudoptics.costmap.deploy.gate import bare_usage_type, gate, judge_workload
from cloudoptics.costmap.deploy.simulate import price_vector
from cloudoptics.costmap.deploy.types import OptionConfig
from cloudoptics.costmap.options.rates import CouldntPrice
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope, scope

CONNECTION_TENANT = text("SELECT tenant_id FROM cloud_connection WHERE id = :c")
# The run's bill lines: only tagged lines (untagged ones can't belong to the run), summed per
# usage type, service and tag set over the judged days. The tag filter itself is in Python
# (``roundtrip.deployment_of``): CUR normalises tag keys.
BILL_LINES = text(
    "SELECT r.usage_date, r.region_id, r.usage_type, r.service_code, "
    "sum(r.usage_quantity) AS quantity, "
    "sum(r.list_cost_usd) AS list, count(r.list_cost_usd) AS listed, count(*) AS n, "
    "sum(r.sp_effective_usd) AS sp, count(r.sp_effective_usd) AS sp_n, "
    "sum(r.ri_effective_usd) AS ri, count(r.ri_effective_usd) AS ri_n, t.tags "
    "FROM cost_resource_daily r JOIN tag_set t ON t.tenant_id = r.tenant_id "
    "AND t.hash = r.tag_set_hash WHERE r.connection_id = :c AND r.provider = 'aws' "
    "AND r.usage_date BETWEEN :first AND :last "
    "GROUP BY r.usage_date, r.region_id, r.usage_type, r.service_code, t.hash, t.tags "
    "ORDER BY r.usage_date, r.usage_type, t.hash"
)
# Deployment A: the snapshot's Auto Scaling group workloads with a node tagged as A of the run.
A_WORKLOADS = text(
    "SELECT w.workload_id, w.group_id FROM map_workload w WHERE w.snapshot_id = :s "
    "AND w.kind = 'asg' AND NOT w.over_limit AND (CAST(:w AS text) IS NULL "
    "OR w.workload_id = CAST(:w AS text)) AND EXISTS (SELECT 1 FROM map_node n "
    "WHERE n.snapshot_id = w.snapshot_id AND n.node_id = ANY(w.node_ids) "
    "AND n.tags ->> 'cloudoptics:roundtrip' = 't25' "
    "AND n.tags ->> 'cloudoptics:deployment' = 'asg') ORDER BY w.workload_id"
)
# #179 verify N1: the connection's quantity per usage type billed in A's Region earlier in the
# month than the judged days: the account's position in the month's tiers (Lambda's Arm
# GB-seconds). Usage of accounts in the billing family that the connection doesn't load is not
# seen; the row says so.
TIER_USAGE = text(
    "SELECT r.usage_type, sum(r.usage_quantity) AS quantity FROM cost_resource_daily r "
    "WHERE r.connection_id = :c AND r.provider = 'aws' AND r.region_id = :region "
    "AND r.usage_date >= :month_start AND r.usage_date < :first "
    "GROUP BY r.usage_type ORDER BY r.usage_type"
)
TIER_POSITION_SOURCE = (
    "the connection's billed quantity in the Region earlier in the month than the judged days; "
    "usage of billing-family accounts the connection doesn't load is not counted"
)
INSERT_RUN = text(
    "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at, options_version, "
    "results) VALUES (:id, :t, :c, 'roundtrip', :at, :v, CAST(:r AS jsonb))"
)
DAY_H = 24
A_ONLY = ("asg",)


async def read_bill_lines(
    db: AsyncSession, connection_id: uuid.UUID, days: tuple[date, date]
) -> list[rt.BillLine]:
    """The connection's tagged bill lines over ``days`` (inclusive), in the caller's scope."""
    rows = await db.execute(BILL_LINES, {"c": connection_id, "first": days[0], "last": days[1]})
    return [
        rt.BillLine(
            usage_type=r.usage_type,
            usage_quantity=Decimal(str(r.quantity)),
            list_cost_usd=None if r.listed != r.n else Decimal(str(r.list)),
            tags={str(k): str(v) for k, v in dict(r.tags or {}).items()},
            service_code=r.service_code,
            usage_date=r.usage_date,
            region=r.region_id,
            sp_usd=None if r.sp_n != r.n else Decimal(str(r.sp)),
            ri_usd=None if r.ri_n != r.n else Decimal(str(r.ri)),
        )
        for r in rows
    ]


async def read_tier_positions(
    db: AsyncSession, connection_id: uuid.UUID, region: str, first: date
) -> dict[str, Decimal]:
    """Bare usage type -> quantity billed from the 1st of ``first``'s month to the day before
    (``TIER_USAGE``), in the caller's scope."""
    rows = await db.execute(
        TIER_USAGE,
        {"c": connection_id, "region": region, "month_start": first.replace(day=1), "first": first},
    )
    out: dict[str, Decimal] = {}
    for r in rows:
        key = bare_usage_type(r.usage_type)
        out[key] = out.get(key, Decimal(0)) + Decimal(str(r.quantity))
    return out


async def write_run(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    results: dict[str, Any],
    options_version: str,
    *,
    at: datetime | None = None,
) -> None:
    """One ``map_judge_run`` row (``kind = 'roundtrip'``), in the caller's tenant scope."""
    await db.execute(
        INSERT_RUN,
        {
            "id": uuid.uuid4(),
            "t": tenant_id,
            "c": connection_id,
            "at": at or datetime.now(UTC),
            "v": options_version,
            "r": json.dumps(results, sort_keys=True),
        },
    )


@dataclass(frozen=True)
class Judged:
    """``run``'s outcome: the rows (one per judged pair) and pair -> why it has no verdict."""

    rows: list[dict[str, Any]]
    no_verdict: dict[str, str] = field(default_factory=dict)


async def run(
    connection_id: uuid.UUID,
    run_from: date,
    run_to: date,
    *,
    workload_id: str | None = None,
    write: bool = True,
    now: datetime | None = None,
) -> Judged:
    """Judge every deployed pair; returns the rows written (or that would be, with ``write``
    False) and each deployed pair's reason for no verdict. A pair's own check failing is that
    pair's no verdict only (#179 verify N3); a check of the whole run failing (the bill, A)
    raises ``roundtrip.CantJudgeError`` with the reason, and nothing is written."""
    now = now or datetime.now(UTC)
    first, last = rt.judged_days(run_from, run_to)
    async with get_sessionmaker()() as db:
        async with db.begin():
            await scheduler_scope(db)
            tenant_id = (await db.execute(CONNECTION_TENANT, {"c": connection_id})).scalar()
        if tenant_id is None:
            raise rt.CantJudgeError("no such connection")
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            lines = await read_bill_lines(db, connection_id, (first, last))
            snapshot = await costs.newest_costed_snapshot(db, connection_id)
            found = (
                []
                if snapshot is None
                else list(await db.execute(A_WORKLOADS, {"s": snapshot, "w": workload_id}))
            )
        # A's bill, once for the run: A's failing is every pair's no verdict. B's and C's own
        # lines are checked in that pair's no verdict below (#179 follow-up F1).
        rt.check_usage_types(lines, A_ONLY)  # before anything else (X16)
        rt.check_coverage(lines, (first, last), A_ONLY)  # every judged day (#179 review B1)
        rt.check_commitments(lines, A_ONLY)  # no commitment-covered compute (#179 review I3)
        if len(found) != 1:
            raise rt.CantJudgeError(
                f"expected one tagged Auto Scaling group workload, found {len(found)}"
                " (pass --workload, and check the application is confirmed and costed)"
            )
        a_id, group_id = found[0].workload_id, found[0].group_id
        read, got = await deploy_jobs.assemble(db, tenant_id, group_id, now=now)
        ctx = next(c for c in got.contexts if c.workload.workload_id == a_id)
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            month_so_far = await read_tier_positions(db, connection_id, ctx.region, first)
    begin = datetime.combine(first, time(0), UTC)
    hours = ((last - first).days + 1) * DAY_H
    demand_h = deploy_jobs.demand_over(read.series.get(a_id), begin, hours)
    if demand_h is None:
        raise rt.CantJudgeError("A's stored series doesn't cover the judged days")
    if ctx.calib is None:
        raise rt.CantJudgeError("A has no CPU-per-request fit")
    rt.check_region(lines, ctx.region, A_ONLY)  # A priced in its Region (#179 review M2)
    # The stack as pinned (#179 review M4): A's instance type from the scaling settings.
    rt.check_deployed(
        ctx.present.context.get("$instance_type")
        if isinstance(ctx.present, OptionConfig)
        else None,
        lines,
        A_ONLY,
    )
    start_how = begin.weekday() * DAY_H

    # A's own check over the judged days, on its compute lines (the gate's ε, X16).
    present = ctx.present
    option = (
        ctx.catalogue.options.get(present.option_id) if isinstance(present, OptionConfig) else None
    )
    a_check = judge_workload(
        a_id,
        present,
        rt.priced_lines(lines, "asg", ctx.workload.primary_node),
        option,
        ctx.calib,
        demand_h,
        ctx.region,
        ctx.rates,
        start_how=start_how,
    )
    a_gate = gate(rt.billed_compute(lines, "asg"), [a_check])
    if a_gate.status != "pass" or a_gate.eps is None:
        raise rt.CantJudgeError(
            f"A's own check didn't pass ({a_gate.status}, {a_gate.reason_key}; "
            f"workload {a_check.status}, {a_check.reason_key})"
        )
    shared = shared_draws(
        a_id,
        demand_h,
        deploy_jobs.weekday_flags(begin, hours, "UTC"),
        ctx.calib,
        float(a_gate.eps),
        local_hour=[h % DAY_H for h in range(hours)],
    )
    results: list[dict[str, Any]] = []
    no_verdict: dict[str, str] = {}
    for pair in rt.PAIRS.values():
        if not rt.billed_quantities(lines, pair.deployment):
            continue  # not deployed (C is optional): no row, the cap stays medium. Never raises.
        # #179 verify N3: a pair's no verdict is that pair's alone; the other is still judged.
        try:
            # The pair's own bill (#179 follow-up F1): what A's check does for the run.
            mine = (pair.deployment,)
            rt.check_usage_types(lines, mine)
            rt.check_coverage(lines, (first, last), mine)
            rt.check_commitments(lines, mine)
            rt.check_region(lines, ctx.region, mine)
            rt.check_deployed(None, lines, mine)
            pv = price_vector(
                ctx.catalogue.options[pair.option],
                pair.variant,
                ctx.region,
                ctx.rates,
                drivers=rt.COMPUTE_DRIVERS[pair.option],
            )
            if isinstance(pv, CouldntPrice):
                raise rt.CantJudgeError(f"{pair.name}: couldn't price ({pv.reason})")
            option = ctx.catalogue.options[pair.option]
            # #179 verify N1: a tiered SKU at the account's monthly position, on both sides.
            tiered = rt.tiered_usage_types(pair, option, ctx.region, ctx.rates)
            if tiered and (first.year, first.month) != (last.year, last.month):
                raise rt.CantJudgeError(
                    f"{pair.name}: the judged days span two months; the tier position restarts"
                )
            positions = {u: month_so_far.get(u, Decimal(0)) for u in tiered}
            pv = rt.with_rates(pv, rt.tier_rates(pair, option, ctx.region, ctx.rates, positions))
            cfg = rt.target_config(pair, ctx.features.latency_avg_s)
            predicted = rt.predict(
                cfg, pv, demand_h, ctx.calib, shared.b, shared.eps, start_how=start_how
            )
            verdict = rt.judge_pair(pair, predicted, lines)
            if verdict is None:  # pragma: no cover - billed_quantities was checked above
                continue
            # #179 review B2: the bill is priced as we price it, and B and C got A's load.
            rt.check_prices(pair, lines, option, ctx.region, ctx.rates, positions=positions)
            quantities = rt.billed_quantities(lines, pair.deployment)
            rt.check_quantities(pair, quantities, demand_h)
        except rt.CantJudgeError as exc:
            no_verdict[pair.name] = str(exc)
            continue
        results.append(
            rt.results_json(
                verdict,
                eps=a_gate.eps,
                window=(first, last),
                billed_quantities=quantities,
                extra={
                    "workload_id": a_id,
                    "run": {"from": run_from.isoformat(), "to": run_to.isoformat()},
                    "price_versions": got.price_versions,
                    "tier_positions": {u: str(q) for u, q in sorted(positions.items())},
                    "predicted_rates": {d: repr(r) for d, r in sorted(pv.terms)},
                    "tier_position_source": TIER_POSITION_SOURCE if positions else None,
                },
            )
        )
    for row in results:  # each row says which pair of the same run had no verdict, and why
        row["no_verdict"] = dict(sorted(no_verdict.items()))
    if write and results:
        async with get_sessionmaker()() as db, db.begin():
            await scope(db, tenant_id=tenant_id)
            for row in results:
                await write_run(
                    db, tenant_id, connection_id, row, ctx.catalogue.options_version, at=now
                )
    return Judged(results, no_verdict)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--connection", type=uuid.UUID, required=True)
    parser.add_argument("--from", dest="run_from", type=date.fromisoformat, required=True)
    parser.add_argument("--to", dest="run_to", type=date.fromisoformat, required=True)
    parser.add_argument("--workload", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        got = asyncio.run(
            run(
                args.connection,
                args.run_from,
                args.run_to,
                workload_id=args.workload,
                write=not args.dry_run,
            )
        )
    except rt.CantJudgeError as exc:
        print(f"No verdict: {exc}", file=sys.stderr)
        return 2
    for row in got.rows:
        print(json.dumps(row, sort_keys=True))
    for name, reason in sorted(got.no_verdict.items()):
        print(f"No verdict for {name}: {reason}", file=sys.stderr)
    if not got.rows:  # nothing judged is never success (#179 follow-up F3)
        if not got.no_verdict:
            print("No pair had billed compute lines: nothing written.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
