"""Load balancer, ECS, EKS and Lambda event source collector for one Region (ADR-023 section 1).

Takes ready clients under the keys ``elbv2``, ``ecs``, ``eks`` and ``lambda``. A client that is
missing is recorded as ``not_called``. Never calls ``lambda:ListFunctions``/``GetFunction*`` (the
environment variables) or ``ecs:DescribeTaskDefinition`` (container environment values): the
Lambda calls here return only the event source and function ARNs.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from cloudoptics.costmap.model import (
    Collected,
    MapNodeRecord,
    keep,
    node_id,
    paged,
    single,
    tags_of,
)

ELB_PAGE_SIZE = 400  # documented maximum PageSize of the ELBv2 Describe calls
ELB_TAG_BATCH = 20  # DescribeTags accepts up to 20 ARNs
ECS_LIST_MAX = 100  # ListClusters / ListServices maxResults
ECS_DESCRIBE_CLUSTERS_BATCH = 100
ECS_DESCRIBE_SERVICES_BATCH = 10
EKS_LIST_MAX = 100
LAMBDA_MAX_ITEMS = 100
# Condition fields whose values are host and path patterns; other condition values (HTTP header
# or query string matches) can hold secrets, so only the field name is kept.
OPEN_CONDITIONS = {"host-header": "HostHeaderConfig", "path-pattern": "PathPatternConfig"}

CALLS = {
    "elbv2": (
        "DescribeLoadBalancers",
        "DescribeListeners",
        "DescribeRules",
        "DescribeTargetGroups",
        "DescribeTargetHealth",
        "DescribeTags",
    ),
    "ecs": ("ListClusters", "DescribeClusters", "ListServices", "DescribeServices"),
    "eks": ("ListClusters", "DescribeCluster", "ListNodegroups", "DescribeNodegroup"),
    "lambda": ("ListEventSourceMappings",),
}


# IAM service prefix of each client key, so coverage names match the permission names.
PREFIX = {"elbv2": "elasticloadbalancing"}


def _chunks(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _record(
    account_id: str, region: str, kind: str, native_id: str, attrs: dict[str, Any], **extra: Any
) -> MapNodeRecord:
    return MapNodeRecord(
        node_id=node_id(account_id, region, native_id),
        kind=kind,
        native_id=native_id,
        account_id=account_id,
        region=region,
        attrs=attrs,
        **extra,
    )


def _actions(actions: Sequence[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out = []
    for act in actions or []:
        arns = [act["TargetGroupArn"]] if act.get("TargetGroupArn") else []
        groups = (act.get("ForwardConfig") or {}).get("TargetGroups") or []
        arns += [
            g["TargetGroupArn"]
            for g in groups
            if g.get("TargetGroupArn") and g["TargetGroupArn"] not in arns
        ]
        out.append({"Type": act.get("Type"), "TargetGroupArns": arns})
    return out


def _conditions(conditions: Sequence[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out = []
    for c in conditions or []:
        field = c.get("Field", "")
        entry: dict[str, Any] = {"Field": field}
        if field in OPEN_CONDITIONS:
            values = (c.get(OPEN_CONDITIONS[field]) or {}).get("Values") or c.get("Values") or []
            entry["Values"] = list(values)
        out.append(entry)
    return out


def _skipped(out: Collected, parents: Sequence[str], children: Sequence[str]) -> None:
    """Mark child calls that never ran because a parent call failed.

    A parent that succeeded with nothing to follow up on is a real "none" and adds nothing.
    """
    if any(out.calls.get(p, "ok") != "ok" for p in parents):
        for child in children:
            if child not in out.calls:
                out.record(child, "not_called")


def _elb(elb: Any, out: Collected, account_id: str, region: str) -> None:
    lb_call = "elasticloadbalancing:DescribeLoadBalancers"
    listener_call = "elasticloadbalancing:DescribeListeners"
    rule_call = "elasticloadbalancing:DescribeRules"
    tg_call = "elasticloadbalancing:DescribeTargetGroups"
    health_call = "elasticloadbalancing:DescribeTargetHealth"
    tags_call = "elasticloadbalancing:DescribeTags"
    # Load balancers and target groups wait for their tags, so each record is built once with
    # them (a record is frozen).
    pending: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    lbs = paged(
        out,
        lb_call,
        elb.describe_load_balancers,
        "LoadBalancers",
        "Marker",
        "NextMarker",
        PageSize=ELB_PAGE_SIZE,
    )
    for lb in lbs:
        arn = lb["LoadBalancerArn"]
        kind = {"application": "alb", "network": "nlb"}.get(lb.get("Type", ""), "other")
        attrs = keep(lb, ("Scheme", "Type", "SecurityGroups"))
        if lb.get("State", {}).get("Code"):
            attrs["State"] = lb["State"]["Code"]
        attrs["AvailabilityZones"] = [
            keep(z, ("ZoneName", "SubnetId")) for z in lb.get("AvailabilityZones", [])
        ]
        pending.append(
            (kind, arn, attrs, {"name": lb.get("LoadBalancerName"), "vpc_id": lb.get("VpcId")})
        )
        for lis in paged(
            out,
            listener_call,
            elb.describe_listeners,
            "Listeners",
            "Marker",
            "NextMarker",
            LoadBalancerArn=arn,
            PageSize=ELB_PAGE_SIZE,
        ):
            lattrs = keep(lis, ("LoadBalancerArn", "Port", "Protocol"))
            lattrs["Actions"] = _actions(lis.get("DefaultActions"))
            out.nodes.append(
                _record(
                    account_id,
                    region,
                    "listener",
                    lis["ListenerArn"],
                    lattrs,
                    arn=lis["ListenerArn"],
                    vpc_id=lb.get("VpcId"),
                )
            )
            for rule in paged(
                out,
                rule_call,
                elb.describe_rules,
                "Rules",
                "Marker",
                "NextMarker",
                ListenerArn=lis["ListenerArn"],
                PageSize=ELB_PAGE_SIZE,
            ):
                rattrs = keep(rule, ("Priority", "IsDefault"))
                rattrs["ListenerArn"] = lis["ListenerArn"]
                rattrs["Conditions"] = _conditions(rule.get("Conditions"))
                rattrs["Actions"] = _actions(rule.get("Actions"))
                out.nodes.append(
                    _record(
                        account_id,
                        region,
                        "listener_rule",
                        rule["RuleArn"],
                        rattrs,
                        arn=rule["RuleArn"],
                        vpc_id=lb.get("VpcId"),
                    )
                )
    _skipped(out, [lb_call], [listener_call, rule_call])
    _skipped(out, [listener_call], [rule_call])

    for tg in paged(
        out,
        tg_call,
        elb.describe_target_groups,
        "TargetGroups",
        "Marker",
        "NextMarker",
        PageSize=ELB_PAGE_SIZE,
    ):
        arn = tg["TargetGroupArn"]
        attrs = keep(tg, ("TargetType", "Protocol", "Port", "LoadBalancerArns"))
        health = single(out, health_call, elb.describe_target_health, TargetGroupArn=arn)
        if health is not None:
            attrs["Targets"] = [
                {
                    **keep(d.get("Target") or {}, ("Id", "Port", "AvailabilityZone")),
                    **(
                        {"State": d["TargetHealth"]["State"]}
                        if (d.get("TargetHealth") or {}).get("State")
                        else {}
                    ),
                }
                for d in health.get("TargetHealthDescriptions", [])
            ]
        pending.append(
            (
                "target_group",
                arn,
                attrs,
                {"name": tg.get("TargetGroupName"), "vpc_id": tg.get("VpcId")},
            )
        )
    _skipped(out, [tg_call], [health_call])

    # Tags last, so a denied DescribeTags leaves every node in place without tags.
    tags: dict[str, dict[str, str]] = {}
    arns = [arn for _, arn, _, _ in pending]
    for batch in _chunks(arns, ELB_TAG_BATCH):
        resp = single(out, tags_call, elb.describe_tags, ResourceArns=list(batch))
        for desc in (resp or {}).get("TagDescriptions", []):
            tags[desc.get("ResourceArn", "")] = tags_of(desc.get("Tags"))
    _skipped(out, [lb_call, tg_call], [tags_call])
    for kind, arn, attrs, extra in pending:
        out.nodes.append(
            _record(account_id, region, kind, arn, attrs, arn=arn, tags=tags.get(arn, {}), **extra)
        )


def _ecs(ecs: Any, out: Collected, account_id: str, region: str) -> None:
    arns = paged(
        out,
        "ecs:ListClusters",
        ecs.list_clusters,
        "clusterArns",
        "nextToken",
        "nextToken",
        maxResults=ECS_LIST_MAX,
    )
    active: list[str] = []
    for batch in _chunks(arns, ECS_DESCRIBE_CLUSTERS_BATCH):
        resp = single(out, "ecs:DescribeClusters", ecs.describe_clusters, clusters=list(batch))
        active += [
            c["clusterArn"] for c in (resp or {}).get("clusters", []) if c.get("status") == "ACTIVE"
        ]
    _skipped(out, ["ecs:ListClusters"], ["ecs:DescribeClusters"])
    _skipped(
        out,
        ["ecs:ListClusters", "ecs:DescribeClusters"],
        ["ecs:ListServices", "ecs:DescribeServices"],
    )
    for cluster in active:
        service_arns = paged(
            out,
            "ecs:ListServices",
            ecs.list_services,
            "serviceArns",
            "nextToken",
            "nextToken",
            cluster=cluster,
            maxResults=ECS_LIST_MAX,
        )
        for batch in _chunks(service_arns, ECS_DESCRIBE_SERVICES_BATCH):
            resp = single(
                out,
                "ecs:DescribeServices",
                ecs.describe_services,
                cluster=cluster,
                services=list(batch),
                include=["TAGS"],
            )
            for s in (resp or {}).get("services", []):
                attrs = keep(s, ("launchType", "desiredCount", "status", "schedulingStrategy"))
                attrs["clusterArn"] = cluster
                attrs["loadBalancers"] = [
                    keep(lb, ("targetGroupArn", "loadBalancerName", "containerPort"))
                    for lb in s.get("loadBalancers", [])
                ]
                vpc = (s.get("networkConfiguration") or {}).get("awsvpcConfiguration")
                if vpc:
                    attrs["networkConfiguration"] = {
                        "awsvpcConfiguration": keep(
                            vpc, ("subnets", "securityGroups", "assignPublicIp")
                        )
                    }
                arn = s["serviceArn"]
                out.nodes.append(
                    _record(
                        account_id,
                        region,
                        "ecs_service",
                        arn,
                        attrs,
                        arn=arn,
                        name=s.get("serviceName"),
                        tags=tags_of(s.get("tags"), "key", "value"),
                    )
                )
    _skipped(out, ["ecs:ListServices"], ["ecs:DescribeServices"])


def _eks(eks: Any, out: Collected, account_id: str, region: str) -> None:
    names: list[Any] = paged(
        out,
        "eks:ListClusters",
        eks.list_clusters,
        "clusters",
        "nextToken",
        "nextToken",
        maxResults=EKS_LIST_MAX,
    )
    for name in names:
        resp = single(out, "eks:DescribeCluster", eks.describe_cluster, name=name)
        cluster = (resp or {}).get("cluster")
        if cluster:
            vpc = cluster.get("resourcesVpcConfig") or {}
            attrs = keep(cluster, ("version", "status"))
            attrs["resourcesVpcConfig"] = keep(vpc, ("vpcId", "subnetIds", "securityGroupIds"))
            out.nodes.append(
                _record(
                    account_id,
                    region,
                    "eks_cluster",
                    name,
                    attrs,
                    arn=cluster.get("arn"),
                    name=name,
                    vpc_id=vpc.get("vpcId"),
                    tags=dict(cluster.get("tags") or {}),
                )
            )
        for group in paged(
            out,
            "eks:ListNodegroups",
            eks.list_nodegroups,
            "nodegroups",
            "nextToken",
            "nextToken",
            clusterName=name,
            maxResults=EKS_LIST_MAX,
        ):
            gresp = single(
                out,
                "eks:DescribeNodegroup",
                eks.describe_nodegroup,
                clusterName=name,
                nodegroupName=group,
            )
            ng = (gresp or {}).get("nodegroup")
            if not ng:
                continue
            attrs = keep(ng, ("instanceTypes", "subnets", "amiType", "capacityType", "status"))
            attrs["clusterName"] = name
            attrs["scalingConfig"] = keep(
                ng.get("scalingConfig") or {}, ("minSize", "maxSize", "desiredSize")
            )
            out.nodes.append(
                _record(
                    account_id,
                    region,
                    "eks_nodegroup",
                    f"{name}/{group}",
                    attrs,
                    arn=ng.get("nodegroupArn"),
                    name=group,
                    tags=dict(ng.get("tags") or {}),
                )
            )
    _skipped(
        out,
        ["eks:ListClusters"],
        ["eks:DescribeCluster", "eks:ListNodegroups", "eks:DescribeNodegroup"],
    )
    _skipped(out, ["eks:ListNodegroups"], ["eks:DescribeNodegroup"])


def _lambda(client: Any, out: Collected, account_id: str, region: str) -> None:
    for m in paged(
        out,
        "lambda:ListEventSourceMappings",
        client.list_event_source_mappings,
        "EventSourceMappings",
        "Marker",
        "NextMarker",
        MaxItems=LAMBDA_MAX_ITEMS,
    ):
        attrs = keep(m, ("EventSourceArn", "FunctionArn", "State"))
        out.nodes.append(_record(account_id, region, "event_source_mapping", m["UUID"], attrs))


def collect(clients: Mapping[str, Any], *, account_id: str, region: str) -> Collected:
    out = Collected()
    steps = {"elbv2": _elb, "ecs": _ecs, "eks": _eks, "lambda": _lambda}
    for service, step in steps.items():
        client = clients.get(service)
        if client is None:
            for op in CALLS[service]:
                out.record(f"{PREFIX.get(service, service)}:{op}", "not_called")
            continue
        step(client, out, account_id, region)
    return out
