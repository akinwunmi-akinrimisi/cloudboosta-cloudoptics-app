"""Facts the report job joins from the snapshot and the bill (ADR-024 §4.1; plan Task 25).

The decision steps read facts by dotted name (``DeployContext.facts``, ``options/facts.yaml``).
This module turns what the report job read into the ones nothing else writes:

**From the snapshot** (``snapshot_facts``):

- ``node.instance_type``: the most common instance type among the workload's instances (ties:
  alphabetical), from DescribeInstances ``InstanceType``; with no instance in the snapshot, an
  Auto Scaling group's own list (DescribeAutoScalingGroups ``Instances[].InstanceType``).
- ``node.az_ids``: an Auto Scaling group's subnets (DescribeAutoScalingGroups
  ``VPCZoneIdentifier``, "One or more comma-separated subnet IDs for the Auto Scaling group.")
  mapped to each subnet's ``AvailabilityZoneId`` (DescribeSubnets), sorted, comma-separated.
  Unknown when the group's settings weren't read or a subnet isn't in the snapshot (M17 reads
  Spot history by AZ ID).
- ``node.ebs_gb_per_instance``: the largest root volume (GB) among the group's instances. The
  root volume is the block device whose ``DeviceName`` is the instance's ``RootDeviceName``
  (``RootVolumeId``, kept by the collector), else the one volume attached to an instance with no
  other block device (``NonRootVolumes`` = 0); its ``Size`` is DescribeVolumes'. Unknown when
  any instance's root volume can't be told (M16 prices the stopped pool's disks).
- ``node.db_class``: the ``DBInstanceClass`` of the database's instances: of an RDS database the
  most common one; of an Aurora cluster the one class all its instances share, else unknown (two
  classes, or a Serverless v2 instance, ``db.serverless``), as M23 prices one class's hours
  (review #262 B1).
- ``node.db_engine`` and ``node.db_licence``: the primary database's ``Engine`` and its
  instances' ``LicenseModel`` (one value, else unknown), so an RDS reservation's engine and
  licence are compared (``commitments.carries_over``).
- ``node.alb_sole_user`` (unknown unless every target group's listed targets all became edges,
  ``lb_reach``): every Application Load Balancer in front of the workload targets, through
  its target groups, only nodes of this workload (``map_edge`` ``targets``); unknown with no ALB.
- ``workload.kind`` of a ``db`` workload (``types.db_fact_kind``) and ``workload.ddb_mode``
  (DescribeTable ``BillingModeSummary.BillingMode``, else its capacity units, ``ddb_mode``:
  ``PAY_PER_REQUEST`` is on-demand,
  ``PROVISIONED`` provisioned).

**From the bill** (``bill_facts``), over the snapshot's cost period, each amount scaled to a
730-hour month (``HOURS_PER_MONTH``, as ``commitments`` counts a month):

- ``bill.read``: the period's lines were read and every one told apart under the workload's
  option (``Billed``), so a usage type absent from them is none; false when the option's
  prices couldn't classify them (stale, refresh failed, region missing) or there is no option;
- ``bill.effective_cost_usd`` and ``bill.list_cost_usd`` (the present's own discount, #177 B1),
  ``bill.commitment_covered_usd`` (Σ Savings Plan and reservation effective cost, X9); each is
  absent when a summed line lacks it (never a partial sum, X9);
- ``bill.qty:<driver>``: Σ usage quantity of the lines each driver of the workload's option
  names (``gate.billed_quantities``), absent when a line can't be told apart (fail closed);
- ``bill.extended_support_hours`` (EKS), ``bill.aurora_io_optimized`` and ``bill.aurora_mixed``
  (Aurora) from those drivers;
- ``bill.io_share`` (Aurora Standard): the I/O lines' list cost over the list cost of every
  AmazonRDS line of the cluster and its instances (backup, Backtrack, replicated write I/O and
  Extended Support included, review #262 RN4), as AWS's 25% is of "total Aurora database
  spending" (Amazon Aurora storage, read 1 Jan 2027); unknown when one of them has no list
  cost.

**History** (``history_of``): the hours the Monte Carlo draws pick whole local days from, with
their local hour and weekday, and the UTC hour of the week of the drawn month's hour 0 (local
midnight of the first of the last 30 complete local days; ``types.History``).

Pure (S40): no AWS, database or model calls.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from cloudoptics.costmap.deploy.gate import Billed, PricedLine
from cloudoptics.costmap.deploy.types import History, db_fact_kind

if TYPE_CHECKING:
    from cloudoptics.costmap.deploy.workloads import Workload
    from cloudoptics.costmap.model import MapNodeRecord, ScalingRow
    from cloudoptics.costmap.options.rates import CouldntPrice

__all__ = [
    "BILL_OPTION",
    "HISTORY_DAYS",
    "HOURS_PER_MONTH",
    "bill_facts",
    "bill_option",
    "history_of",
    "snapshot_facts",
]

HOURS_PER_MONTH = Decimal(730)
#: Days of stored hourly demand handed to the draws: 56 complete local days (``draws``) and one
#: more, so a time zone's partial first day never costs one.
HISTORY_DAYS = 57
MONTH_DAYS = 30
_HOUR = timedelta(hours=1)
_MICRO = Decimal("0.000001")
_DDB_MODE = {"PAY_PER_REQUEST": "on_demand", "PROVISIONED": "provisioned"}
#: The catalogue option whose terms name a workload's bill lines when its present couldn't be
#: built, by ``workload.kind``.
BILL_OPTION: Mapping[str, str] = {
    "asg": "ec2_on_demand",
    "ec2": "ec2_on_demand",
    "lambda": "lambda_event",
    "aurora": "aurora_provisioned",
    "rds": "rds_instance",
    "eks_nodegroup": "eks_control_plane",
}
#: The CUR product code (and Price List service code) of Aurora's lines: instances, storage,
#: I/O, backup, Backtrack, replicated write I/O, Extended Support.
AURORA_SERVICE = "AmazonRDS"
#: The Aurora options' variants (aurora_provisioned.yaml): engine x storage configuration.
AURORA_ENGINES: Mapping[str, str] = {"aurora-mysql": "mysql", "aurora-postgresql": "postgresql"}
AURORA_STORAGE: Mapping[str, str] = {
    f"{engine}_{storage}": storage
    for engine in AURORA_ENGINES.values()
    for storage in ("standard", "io_optimized")
}


def _repriced(usage: str) -> bool:
    """An Aurora bill line (usage type without its Region prefix, lower case) that the storage
    switch reprices but ``aurora_provisioned``'s terms may not count (review #262 B1): an
    instance class's hours (``InstanceUsage:<class>``, ``InstanceUsageIOOptimized:<class>``),
    or capacity billed in ACUs (``Aurora:ServerlessV2Usage``, ``Aurora:ServerlessUsage``,
    ``Aurora:IO-OptimizedLimitlessACUUsage``; AmazonRDS bulk offer 20261218175724, read
    31 Dec 2026). Aurora pricing: Serverless v2 is billed per ACU-hour, at another rate under
    I/O-Optimized (https://aws.amazon.com/rds/aurora/pricing/, read 31 Dec 2026)."""
    return usage.startswith("instanceusage") or "serverless" in usage or "acuusage" in usage


def _aurora_class(classes: Sequence[str]) -> str | None:
    """An Aurora cluster's one instance class, else unknown: M23 prices one class's hours
    (review #262 B1). A cluster can mix classes, and Serverless v2 instances
    (``db.serverless``) with provisioned ones ("a mixed-configuration cluster", How Aurora
    Serverless v2 works, read 31 Dec 2026)."""
    one = _one(classes)
    return None if one == "db.serverless" else one


def aurora_variant(engine: object, storage: str) -> str | None:
    """The Aurora option variant of a cluster's ``Engine`` as read and a storage configuration,
    ``None`` when the engine is not one the Price List prices as Aurora."""
    prefix = AURORA_ENGINES.get(engine.strip().lower()) if isinstance(engine, str) else None
    return None if prefix is None else f"{prefix}_{storage}"


def _q(x: Decimal) -> Decimal:
    return x.quantize(_MICRO, rounding=ROUND_HALF_EVEN)


def _most_common(values: Sequence[str]) -> str | None:
    if not values:
        return None
    counts = Counter(values)
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _of_kind(w: Workload, nodes: Mapping[str, MapNodeRecord], kind: str) -> list[MapNodeRecord]:
    return [nodes[n] for n in w.node_ids if n in nodes and nodes[n].kind == kind]


def _attr_str(node: MapNodeRecord, name: str) -> str | None:
    value = node.attrs.get(name)
    return value if isinstance(value, str) and value else None


def _asg_instance_types(w: Workload, scaling: Sequence[ScalingRow]) -> list[str]:
    group = next(
        (r.config for r in scaling if r.node_id == w.primary_node and r.source == "asg"), None
    )
    listed = (group or {}).get("Instances")
    if not isinstance(listed, list):
        return []
    return [
        i["InstanceType"]
        for i in listed
        if isinstance(i, dict) and isinstance(i.get("InstanceType"), str) and i["InstanceType"]
    ]


def _az_ids(
    w: Workload, nodes: Mapping[str, MapNodeRecord], scaling: Sequence[ScalingRow]
) -> str | None:
    group = next(
        (r.config for r in scaling if r.node_id == w.primary_node and r.source == "asg"), None
    )
    ok = any(
        r.node_id == w.primary_node and r.source == "asg" and r.coverage == "ok" for r in scaling
    )
    zone = (group or {}).get("VPCZoneIdentifier") if ok else None
    if not isinstance(zone, str) or not zone.strip():
        return None
    subnets = {
        n.native_id: n.attrs.get("AvailabilityZoneId") for n in nodes.values() if n.kind == "subnet"
    }
    found: set[str] = set()
    for subnet in (s.strip() for s in zone.split(",")):
        if not subnet:
            continue
        az = subnets.get(subnet)
        if not isinstance(az, str) or not az:
            return None  # a subnet the snapshot doesn't hold: unknown, never a partial list
        found.add(az)
    return ",".join(sorted(found)) or None


def _root_gb(instance: MapNodeRecord, volumes: Sequence[MapNodeRecord]) -> float | None:
    mine = [v for v in volumes if instance.native_id in (v.attrs.get("InstanceIds") or [])]
    root_id = _attr_str(instance, "RootVolumeId")
    if root_id is not None:
        root = next((v for v in mine if v.native_id == root_id), None)
    elif instance.attrs.get("NonRootVolumes") == 0 and len(mine) == 1:
        root = mine[0]
    else:
        root = None
    size = None if root is None else root.attrs.get("Size")
    if not isinstance(size, int | float) or isinstance(size, bool) or size <= 0:
        return None
    return float(size)


def _ebs_gb(w: Workload, nodes: Mapping[str, MapNodeRecord]) -> float | None:
    instances = _of_kind(w, nodes, "ec2_instance")
    volumes = [n for n in nodes.values() if n.kind == "ebs_volume"]
    sizes = [_root_gb(i, volumes) for i in instances]
    if not sizes or any(s is None for s in sizes):
        return None
    return max(s for s in sizes if s is not None)


def _one(values: Sequence[str | None]) -> str | None:
    """The one value they all share, else unknown."""
    seen = set(values)
    if len(seen) != 1 or None in seen:
        return None
    return seen.pop()


def lb_reach(
    lb_groups: Mapping[str, set[str] | frozenset[str]],
    group_targets: Mapping[str, set[str] | frozenset[str]],
    listed: Mapping[str, object],
) -> dict[str, frozenset[str] | None]:
    """Per load balancer, the nodes its target groups target, or None when they can't all be
    seen (fix round 1, 2): a group with no target list (DescribeTargetHealth not read), a group
    whose listed targets didn't all become an edge (an IP target in a peered VPC or on premises,
    one matching two interfaces, a target not in the snapshot), or a load balancer with no
    target group edge. ``listed`` is each group's ``Targets`` attribute (Id per target)."""
    out: dict[str, frozenset[str] | None] = {}
    for lb, groups in lb_groups.items():
        reached: set[str] = set()
        known = bool(groups)
        for tg in groups:
            targets = listed.get(tg)
            if not isinstance(targets, list):
                known = False
                break
            ids = targets_ids(targets)
            edges = group_targets.get(tg, set())
            if any(i.startswith("#") for i in ids) or len(ids) != len(edges):
                known = False
                break
            reached |= edges
        out[lb] = frozenset(reached) if known else None
    return out


def targets_ids(targets: list[object]) -> set[str]:
    """The distinct target ids of a ``Targets`` list; a target without an Id counts as
    ``#<index>``, which makes the group's reach unknown."""
    return {
        str(t.get("Id")) if isinstance(t, dict) and t.get("Id") else f"#{i}"
        for i, t in enumerate(targets)
    }


def _alb_sole_user(
    w: Workload,
    nodes: Mapping[str, MapNodeRecord],
    targets: Mapping[str, frozenset[str] | None],
) -> bool | None:
    """True only when every ALB in front of the workload is known to target only its nodes;
    False when one targets another node; unknown (None) otherwise, never True by default."""
    albs = [n for n in w.front_door_ids if n in nodes and nodes[n].kind == "alb"]
    if not albs:
        return None
    own = set(w.node_ids)
    seen = [targets.get(n) for n in albs]
    if any(t is not None and not t <= own for t in seen):
        return False
    if any(t is None for t in seen):
        return None
    return True


def snapshot_facts(
    w: Workload,
    nodes: Mapping[str, MapNodeRecord],
    scaling: Sequence[ScalingRow],
    targets: Mapping[str, frozenset[str] | None],
) -> dict[str, object]:
    """The ``node.*`` and ``workload.*`` facts of one workload from its snapshot (module
    docstring). ``targets`` holds, per load balancer node, the nodes its target groups target."""
    out: dict[str, object] = {"node.alb_sole_user": _alb_sole_user(w, nodes, targets)}
    instances = _of_kind(w, nodes, "ec2_instance")
    if w.kind in ("asg", "ec2_set"):
        types = [t for t in (_attr_str(i, "InstanceType") for i in instances) if t]
        if not types and w.kind == "asg":
            types = _asg_instance_types(w, scaling)
        out["node.instance_type"] = _most_common(types)
        out["node.ebs_gb_per_instance"] = _ebs_gb(w, nodes)
    if w.kind == "asg":
        out["node.az_ids"] = _az_ids(w, nodes, scaling)
    if w.kind == "db":
        primary = nodes.get(w.primary_node)
        engine = None if primary is None else _attr_str(primary, "Engine")
        out["workload.kind"] = db_fact_kind(None if primary is None else primary.kind, engine)
        dbs = _of_kind(w, nodes, "rds_instance")
        classes = [c for c in (_attr_str(d, "DBInstanceClass") for d in dbs) if c]
        aurora = out["workload.kind"] == "aurora"
        out["node.db_class"] = _aurora_class(classes) if aurora else _most_common(classes)
        out["node.db_engine"] = engine
        out["node.db_licence"] = _one([_attr_str(d, "LicenseModel") for d in dbs])
        if primary is not None and primary.kind == "dynamodb_table":
            out["workload.ddb_mode"] = ddb_mode(primary.attrs)
    return out


def ddb_mode(attrs: Mapping[str, object]) -> str | None:
    """A DynamoDB table's capacity mode from DescribeTable (fix round 1, 9): its
    ``BillingModeSummary.BillingMode``, else its ``ProvisionedThroughput``. On-demand tables
    report 0 read and write capacity units ("For a table ... that uses on-demand capacity mode
    (``PAY_PER_REQUEST``), this value is 0", ProvisionedThroughputDescription) and a provisioned
    table has at least 1 of each (ProvisionedThroughput, "Minimum value of 1"). Anything else
    (either unit missing, one zero and one not) is unknown."""
    mode = _DDB_MODE.get(str(attrs.get("BillingMode")))
    if mode is not None:
        return mode
    read, write = attrs.get("ReadCapacityUnits"), attrs.get("WriteCapacityUnits")
    if not isinstance(read, int) or not isinstance(write, int):
        return None
    if read > 0 and write > 0:
        return "provisioned"
    if read == 0 and write == 0:
        return "on_demand"
    return None


def bill_option(fact_kind: object, launch_type: object) -> str | None:
    """The option whose terms name the workload's bill lines when no present was built."""
    if fact_kind == "ecs_service" and launch_type == "fargate":
        return "ecs_fargate"
    return BILL_OPTION.get(str(fact_kind)) if isinstance(fact_kind, str) else None


def bill_facts(
    lines: Sequence[PricedLine], billed: Billed | CouldntPrice | None, period_days: int
) -> dict[str, Decimal | bool]:
    """The ``bill.*`` facts of one workload (module docstring); ``billed`` is
    ``gate.billed_quantities`` under the workload's option, or ``None`` without one."""
    if period_days <= 0:
        raise ValueError("a bill period has at least one day")
    scale = HOURS_PER_MONTH / Decimal(period_days * 24)
    out: dict[str, Decimal | bool] = {"read": isinstance(billed, Billed)}

    def total(values: Sequence[Decimal | None]) -> Decimal | None:
        if any(v is None for v in values):
            return None
        return _q(sum((v for v in values if v is not None), Decimal(0)) * scale)

    effective = total([x.effective_cost_usd for x in lines])
    listed = total([x.list_cost_usd if x.list_complete else None for x in lines])
    covered = total([x.covered_usd for x in lines])
    for key, value in (
        ("effective_cost_usd", effective),
        ("list_cost_usd", listed),
        ("commitment_covered_usd", covered),
    ):
        if value is not None:
            out[key] = value
    if billed is None or not isinstance(billed, Billed):
        return out
    for driver, qty in sorted(billed.quantity.items()):
        out[f"qty:{driver}"] = _q(qty * scale)
    if "extended_cluster_hours" in billed.quantity or "standard_cluster_hours" in billed.quantity:
        out["extended_support_hours"] = _q(
            billed.quantity.get("extended_cluster_hours", Decimal(0)) * scale
        )
    storage = {AURORA_STORAGE.get(v) for v in billed.variants}
    if {"io_requests", "instance_hours"} & set(billed.quantity) and storage & {
        "standard",
        "io_optimized",
    }:
        # Review #262 B1: lines the switch reprices that no term counts (another instance
        # class, Serverless capacity) make the cluster mixed: M23 can't price them.
        repriced = {u: c for u, c in billed.unnamed.items() if _repriced(u)}
        classes = {*billed.usage_types.get("instance_hours", ())}
        classes |= {u for u in repriced if u.startswith("instanceusage")}
        mixed = len(classes) > 1 or any(not u.startswith("instanceusage") for u in repriced)
        if storage == {"io_optimized"}:
            out["aurora_io_optimized"] = True
            out["aurora_mixed"] = mixed
        elif storage == {"standard"}:
            out["aurora_io_optimized"] = False
            out["aurora_mixed"] = mixed
            # AURORA-IO-SHARE (review #262 RN4): the share is of the cluster's whole Aurora
            # bill, every AmazonRDS line of its cluster and instances, not only the lines the
            # switch reprices: AWS's 25% is of "total Aurora database spending" (backup,
            # Backtrack, replicated write I/O and Extended Support too). A line without its
            # list cost leaves the whole, and the share, unknown (X9).
            costs = [
                x.list_cost_usd if x.list_complete else None
                for x in lines
                if x.service_code == AURORA_SERVICE
            ]
            io = billed.list_usd.get("io_requests", Decimal(0))
            if io is not None and all(c is not None for c in costs):
                whole = sum((c for c in costs if c is not None), Decimal(0))
                if whole > 0:
                    out["io_share"] = _q(io / whole)
    return out


def history_of(
    values: Sequence[float | None], start: datetime, end: datetime, tz: str
) -> History | None:
    """The last ``HISTORY_DAYS`` of an hourly series that starts at ``start`` (UTC), ending at
    ``end``; ``None`` when the series ends before ``end`` or holds no whole local day."""
    begin = max(end - timedelta(days=HISTORY_DAYS), start)
    offset = -(-int((begin - start).total_seconds()) // 3600)  # whole hours, rounded up
    first = start + offset * _HOUR
    hours = int((end - first).total_seconds() // 3600)
    if hours <= 0 or offset + hours > len(values):
        return None
    where = ZoneInfo(tz)
    local = [(first + h * _HOUR).astimezone(where) for h in range(hours)]
    local_hour = tuple(t.hour for t in local)
    whole = list(range(24))
    starts = [i for i in range(hours - 23) if list(local_hour[i : i + 24]) == whole]
    if not starts:
        return None
    last_day = local[starts[-1]].date()
    month0 = datetime.combine(last_day - timedelta(days=MONTH_DAYS - 1), time(0), tzinfo=where)
    at = month0.astimezone(UTC)
    return History(
        demand_h=tuple(values[offset : offset + hours]),
        weekday_h=tuple(t.weekday() < 5 for t in local),
        local_hour=local_hour,
        month_start_how=at.weekday() * 24 + at.hour,
    )
