"""Account-wide collectors, run once per account (ADR-023 section 1).

Takes ready clients under the keys ``s3``, ``route53`` and ``resource_explorer`` (one client
each) and ``cloudformation_by_region``, ``tagging_by_region`` and ``appregistry_by_region``
(Region to client). ``s3_by_region`` is optional: a bucket's tags are read through the client
for the bucket's own Region when it is there, and through ``s3`` otherwise. A missing client is
recorded as ``not_called``. Only list calls run, each keeping the allow-listed fields below:

- S3 keeps the bucket name, Region and tags; objects are never listed.
- Route 53 keeps the zone name and record count; ``ListResourceRecordSets`` is never called.
- CloudFormation uses ``ListStacks`` and ``ListStackResources`` only: no ``DescribeStacks`` (stack
  parameters and outputs) and no ``GetTemplate``.
- Tagging gives an ARN to tags map that discovery merges into nodes.
- AppRegistry applications become ``aws_application`` nodes.
- Resource Explorer ``ListResources`` runs without a view. Any error means "not available" and
  never fails the snapshot (real-account test T8).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import ClientError

from cloudoptics.costmap.model import (
    Collected,
    MapNodeRecord,
    keep,
    node_id,
    paged,
    partition_for,
    single,
    skip_children,
    tags_of,
)

# Largest documented page size per call (botocore service models, read 15 Dec 2026).
S3_MAX_BUCKETS = 10000
ROUTE53_MAX_ITEMS = "100"
TAGGING_PER_PAGE = 100
APPREGISTRY_MAX_RESULTS = 100
RESOURCE_EXPLORER_MAX_RESULTS = 1000

# S7: bounded work per run. Past a cap the nodes are kept without the detail and the verdict for
# the call is "error".
MAX_BUCKET_TAG_CALLS = 1000  # GetBucketTagging, per account
MAX_STACKS = 500  # ListStackResources, per Region
MAX_APPLICATIONS = 500  # GetApplication, per Region

# Stacks that still hold resources (a stack that is deleted, or only a change set, holds none).
ACTIVE_STACK_STATUSES: tuple[str, ...] = (
    "CREATE_IN_PROGRESS",
    "CREATE_FAILED",
    "CREATE_COMPLETE",
    "ROLLBACK_IN_PROGRESS",
    "ROLLBACK_FAILED",
    "ROLLBACK_COMPLETE",
    "DELETE_IN_PROGRESS",
    "DELETE_FAILED",
    "UPDATE_IN_PROGRESS",
    "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS",
    "UPDATE_COMPLETE",
    "UPDATE_FAILED",
    "UPDATE_ROLLBACK_IN_PROGRESS",
    "UPDATE_ROLLBACK_FAILED",
    "UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS",
    "UPDATE_ROLLBACK_COMPLETE",
    "IMPORT_IN_PROGRESS",
    "IMPORT_COMPLETE",
    "IMPORT_ROLLBACK_IN_PROGRESS",
    "IMPORT_ROLLBACK_FAILED",
    "IMPORT_ROLLBACK_COMPLETE",
)

# Resource Explorer resource types (the "Supported resource types" page) that another collector
# reads or draws. Everything else Resource Explorer finds is counted in ``uncovered``.
COVERED_RESOURCE_TYPES: frozenset[str] = frozenset(
    {
        "ec2:instance",
        "ec2:volume",
        "ec2:vpc",
        "ec2:subnet",
        "ec2:route-table",
        "ec2:internet-gateway",
        "ec2:egress-only-internet-gateway",
        "ec2:natgateway",
        "ec2:vpc-endpoint",
        "ec2:vpc-peering-connection",
        "ec2:transit-gateway-attachment",
        "ec2:security-group",
        "ec2:security-group-rule",
        "ec2:network-interface",
        "ec2:elastic-ip",
        "elasticloadbalancing:loadbalancer",
        "elasticloadbalancing:loadbalancer/app",
        "elasticloadbalancing:loadbalancer/net",
        "elasticloadbalancing:listener/app",
        "elasticloadbalancing:listener/net",
        "elasticloadbalancing:listener-rule/app",
        "elasticloadbalancing:targetgroup",
        "ecs:service",
        "eks:cluster",
        "lambda:event-source-mapping",
        "rds:db",
        "rds:cluster",
        "rds:subgrp",
        "elasticache:cluster",
        "elasticache:replicationgroup",
        "elasticache:subnetgroup",
        "dynamodb:table",
        "sqs:queue",
        "sns:topic",
        "s3:bucket",
        "route53:hostedzone",
        "cloudformation:stack",
        "servicecatalog:applications",
        "apigateway:restapis",
        "apigateway:apis",
        "apigateway:vpclinks",
    }
)

OTHER_REGION_BUCKETS = "s3:bucket (other Regions)"
S3_LIST = "s3:ListAllMyBuckets"
S3_TAGS = "s3:GetBucketTagging"
ROUTE53_LIST = "route53:ListHostedZones"
CFN_STACKS = "cloudformation:ListStacks"
CFN_RESOURCES = "cloudformation:ListStackResources"
TAGGING = "tag:GetResources"
APP_LIST = "servicecatalog:ListApplications"
APP_GET = "servicecatalog:GetApplication"
EXPLORER = "resource-explorer-2:ListResources"


@dataclass
class AccountCollected(Collected):
    # Stack name by physical resource id as ListStackResources gives it. An ARN is the key as it
    # is (it names its Region). Any other id (bucket name, instance id, ...) is keyed by the tuple
    # (region, physical id), so a same-named resource in two Regions does not collide.
    stack_of: dict[str | tuple[str, str], str] = field(default_factory=dict)
    # Resource Explorer resource type to count, for types no collector covers.
    uncovered: dict[str, int] = field(default_factory=dict)
    # Resource ARN to its tags (tag:GetResources); discovery merges these into nodes.
    tags_by_arn: dict[str, dict[str, str]] = field(default_factory=dict)


def _record(
    account_id: str,
    region: str | None,
    kind: str,
    native_id: str,
    attrs: dict[str, Any],
    **extra: Any,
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


def _not_called(out: Collected, *actions: str) -> None:
    for action in actions:
        out.record(action, "not_called")


def _bucket_tags(client: Any, bucket: str) -> dict[str, Any]:
    """GetBucketTagging, where "no tag set" is an answer (no tags), not a failure."""
    try:
        return dict(client.get_bucket_tagging(Bucket=bucket))
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "NoSuchTagSet":
            return {"TagSet": []}
        raise


def _s3(
    clients: Mapping[str, Any], out: AccountCollected, account_id: str, regions: Sequence[str]
) -> None:
    s3 = clients.get("s3")
    if s3 is None:
        _not_called(out, S3_LIST, S3_TAGS)
        return
    by_region: Mapping[str, Any] = clients.get("s3_by_region") or {}
    buckets = paged(
        out,
        S3_LIST,
        s3.list_buckets,
        "Buckets",
        "ContinuationToken",
        "ContinuationToken",
        MaxBuckets=S3_MAX_BUCKETS,
    )
    skip_children(out, [S3_LIST], [S3_TAGS])
    calls = 0
    other = 0
    for bucket in buckets:
        name = bucket.get("Name")
        if not name:
            out.record(S3_LIST, "error")
            continue
        region = bucket.get("BucketRegion")
        if not isinstance(region, str) or region not in regions:
            other += 1
            continue
        tags: dict[str, str] = {}
        if calls >= MAX_BUCKET_TAG_CALLS:
            out.record(S3_TAGS, "error")
        else:
            calls += 1
            # The bucket's own Region: one call, no retry across Regions. A redirect or a
            # malformed-header answer is this call's "error".
            client = by_region.get(region, s3)
            resp = single(out, S3_TAGS, _tag_reader(client), Bucket=name)
            tags = tags_of((resp or {}).get("TagSet"))
        arn = bucket.get("BucketArn") or f"arn:{partition_for(region)}:s3:::{name}"
        out.nodes.append(
            _record(
                account_id,
                region,
                "s3_bucket",
                name,
                {"Name": name, "BucketRegion": region},
                arn=arn,
                name=name,
                tags=tags,
            )
        )
    if other:
        out.uncovered[OTHER_REGION_BUCKETS] = other


def _tag_reader(client: Any) -> Any:
    def read(**kw: Any) -> dict[str, Any]:
        return _bucket_tags(client, kw["Bucket"])

    return read


def _route53(
    clients: Mapping[str, Any], out: AccountCollected, account_id: str, regions: Sequence[str]
) -> None:
    client = clients.get("route53")
    if client is None:
        _not_called(out, ROUTE53_LIST)
        return
    partition = partition_for(regions[0]) if regions else "aws"
    zones = paged(
        out,
        ROUTE53_LIST,
        client.list_hosted_zones,
        "HostedZones",
        "Marker",
        "NextMarker",
        MaxItems=ROUTE53_MAX_ITEMS,
    )
    for zone in zones:
        if not zone.get("Id"):
            out.record(ROUTE53_LIST, "error")
            continue
        zone_id = zone["Id"].rsplit("/", 1)[-1]
        out.nodes.append(
            _record(
                account_id,
                None,
                "route53_zone",
                zone_id,
                keep(zone, ("ResourceRecordSetCount",)),
                arn=f"arn:{partition}:route53:::hostedzone/{zone_id}",
                name=zone.get("Name"),
            )
        )


def _stack_attrs(stack: dict[str, Any], resources: list[dict[str, Any]] | None) -> dict[str, Any]:
    attrs = keep(stack, ("StackName", "StackStatus", "ParentId", "RootId"))
    if resources is not None:
        attrs["Resources"] = [
            keep(r, ("LogicalResourceId", "PhysicalResourceId", "ResourceType")) for r in resources
        ]
    return attrs


def _cloudformation(
    clients: Mapping[str, Any], out: AccountCollected, account_id: str, regions: Sequence[str]
) -> None:
    by_region: Mapping[str, Any] = clients.get("cloudformation_by_region") or {}
    for region in regions:
        client = by_region.get(region)
        if client is None:
            _not_called(out, CFN_STACKS, CFN_RESOURCES)
            continue
        part = Collected()
        stacks = paged(
            part,
            CFN_STACKS,
            client.list_stacks,
            "StackSummaries",
            "NextToken",
            "NextToken",
            StackStatusFilter=list(ACTIVE_STACK_STATUSES),
        )
        skip_children(part, [CFN_STACKS], [CFN_RESOURCES])
        for index, stack in enumerate(stacks):
            stack_id = stack.get("StackId")
            if not stack_id or not stack.get("StackName"):
                part.record(CFN_STACKS, "error")
                continue
            resources: list[dict[str, Any]] | None = None
            if index >= MAX_STACKS:
                part.record(CFN_RESOURCES, "error")
            else:
                resources = paged(
                    part,
                    CFN_RESOURCES,
                    client.list_stack_resources,
                    "StackResourceSummaries",
                    "NextToken",
                    "NextToken",
                    StackName=stack_id,
                )
                for r in resources:
                    physical = r.get("PhysicalResourceId")
                    if physical:
                        key = physical if physical.startswith("arn:") else (region, physical)
                        out.stack_of.setdefault(key, stack["StackName"])
            part.nodes.append(
                _record(
                    account_id,
                    region,
                    "cfn_stack",
                    stack_id,
                    _stack_attrs(stack, resources),
                    arn=stack_id,
                    name=stack.get("StackName"),
                )
            )
        out.extend(part)


def _tagging(clients: Mapping[str, Any], out: AccountCollected, regions: Sequence[str]) -> None:
    by_region: Mapping[str, Any] = clients.get("tagging_by_region") or {}
    for region in regions:
        client = by_region.get(region)
        if client is None:
            _not_called(out, TAGGING)
            continue
        for item in paged(
            out,
            TAGGING,
            client.get_resources,
            "ResourceTagMappingList",
            "PaginationToken",
            "PaginationToken",
            ResourcesPerPage=TAGGING_PER_PAGE,
        ):
            if not item.get("ResourceARN"):
                out.record(TAGGING, "error")
                continue
            out.tags_by_arn[item["ResourceARN"]] = tags_of(item.get("Tags"))


def _appregistry(
    clients: Mapping[str, Any], out: AccountCollected, account_id: str, regions: Sequence[str]
) -> None:
    by_region: Mapping[str, Any] = clients.get("appregistry_by_region") or {}
    for region in regions:
        client = by_region.get(region)
        if client is None:
            _not_called(out, APP_LIST, APP_GET)
            continue
        part = Collected()
        apps = paged(
            part,
            APP_LIST,
            client.list_applications,
            "applications",
            "nextToken",
            "nextToken",
            maxResults=APPREGISTRY_MAX_RESULTS,
        )
        skip_children(part, [APP_LIST], [APP_GET])
        for index, listed in enumerate(apps):
            if not listed.get("id") or not listed.get("arn"):
                part.record(APP_LIST, "error")
                continue
            detail: dict[str, Any] | None = None
            if index >= MAX_APPLICATIONS:
                part.record(APP_GET, "error")
            else:
                detail = single(part, APP_GET, client.get_application, application=listed["id"])
            app = detail or listed
            arn = app.get("arn") or listed["arn"]
            part.nodes.append(
                _record(
                    account_id,
                    region,
                    "aws_application",
                    arn,
                    keep(app, ("id", "name", "applicationTag", "associatedResourceCount")),
                    arn=arn,
                    name=app.get("name"),
                    tags=dict((detail or {}).get("tags") or {}),
                )
            )
        out.extend(part)


def _explorer(clients: Mapping[str, Any], out: AccountCollected) -> None:
    client = clients.get("resource_explorer")
    if client is None:
        _not_called(out, EXPLORER)
        return
    probe = Collected()
    resources = paged(
        probe,
        EXPLORER,
        client.list_resources,
        "Resources",
        "NextToken",
        "NextToken",
        MaxResults=RESOURCE_EXPLORER_MAX_RESULTS,
    )
    if probe.calls[EXPLORER] != "ok":
        # No index, no view, no permission: all mean the cross-check is not available. A partial
        # count would read as a complete one, so none is kept.
        out.record(EXPLORER, "not_available")
        return
    out.record(EXPLORER, "ok")
    counts = Counter(
        r["ResourceType"]
        for r in resources
        if r.get("ResourceType") and r["ResourceType"] not in COVERED_RESOURCE_TYPES
    )
    out.uncovered.update(counts)


def collect(
    clients: Mapping[str, Any], *, account_id: str, regions: Sequence[str]
) -> AccountCollected:
    out = AccountCollected()
    _s3(clients, out, account_id, regions)
    _route53(clients, out, account_id, regions)
    _cloudformation(clients, out, account_id, regions)
    _tagging(clients, out, regions)
    _appregistry(clients, out, account_id, regions)
    _explorer(clients, out)
    return out
