"""Data store and serverless collector for one Region (ADR-023 section 1).

Takes ready clients under the keys ``rds``, ``elasticache``, ``dynamodb``, ``sqs``, ``sns``,
``apigateway`` and ``apigatewayv2``. A client that is missing is recorded as ``not_called``.
Only list and describe calls run, each keeping the allow-listed fields below:

- RDS never keeps the master user name, database name, endpoint, secret or parameter values.
- SQS asks ``GetQueueAttributes`` for ``QueueArn``, ``RedrivePolicy`` and ``CreatedTimestamp``
  only, never ``All``.
- The creation time of a queue (``CreatedTimestamp``, epoch seconds as a string) and of a REST
  API (``createdDate``) is kept from the calls already made, so a queue or API deleted and made
  again under the same name (CloudWatch continues the old one's series) reads as unknown before
  it was made (DEMAND-RECREATE, ADR-024 §2.4).
- SNS lists topics only; ``ListSubscriptions*`` returns endpoints (ADR-023 Q2, denied).
- API Gateway uses ``GetRestApis``, ``GetVpcLinks`` and ``GetApis`` only, never ``/apikeys``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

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
RDS_MAX_RECORDS = 100
ELASTICACHE_MAX_RECORDS = 100
ELASTICACHE_SERVERLESS_MAX = 50
DYNAMODB_LIST_LIMIT = 100
SQS_LIST_MAX = 1000
# GetRestApis and GetVpcLinks: "The default value is 25 and the maximum value is 500" (limit),
# next page via ``position``. Sources, read 16 Dec 2026:
# https://docs.aws.amazon.com/apigateway/latest/api/API_GetRestApis.html
# https://docs.aws.amazon.com/apigateway/latest/api/API_GetVpcLinks.html
APIGATEWAY_LIMIT = 500
# GetApis (v2) documents maxResults only as a string, "The maximum number of elements to be
# returned for this resource", with no default or maximum (the botocore model says the same and
# pages it by NextToken), so no page size is sent and every NextToken is followed instead; a
# made-up size could be refused as BadRequestException. Source, read 16 Dec 2026:
# https://docs.aws.amazon.com/apigatewayv2/latest/api-reference/apis.html (GET /v2/apis)

# S7: one GetQueueAttributes per queue, no more than this many per Region. Past it the verdict for
# sqs:GetQueueAttributes is "error" and the queues already read are kept.
MAX_QUEUES_PER_REGION = 1000
# S7: one DescribeTable per table, no more than this many per Region (same rule as queues).
MAX_TABLES_PER_REGION = 1000

CALLS = {
    "rds": ("DescribeDBInstances", "DescribeDBClusters", "DescribeDBSubnetGroups"),
    "elasticache": (
        "DescribeCacheClusters",
        "DescribeReplicationGroups",
        "DescribeServerlessCaches",
        "DescribeCacheSubnetGroups",
    ),
    "dynamodb": ("ListTables", "DescribeTable"),
    "sqs": ("ListQueues", "GetQueueAttributes"),
    "sns": ("ListTopics",),
}
APIGATEWAY_ACTION = "apigateway:GET"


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


def _ids(items: Sequence[dict[str, Any]] | None, field: str) -> list[str]:
    return [i[field] for i in items or [] if i.get(field)]


def _subnets(group: dict[str, Any]) -> dict[str, Any]:
    return {
        "Subnets": [
            {
                "SubnetIdentifier": s["SubnetIdentifier"],
                "SubnetAvailabilityZone": {"Name": s["SubnetAvailabilityZone"]["Name"]},
            }
            for s in group.get("Subnets", [])
            if s.get("SubnetIdentifier") and (s.get("SubnetAvailabilityZone") or {}).get("Name")
        ]
    }


def _rds(rds: Any, out: Collected, account_id: str, region: str) -> None:
    page = {"MaxRecords": RDS_MAX_RECORDS}
    for i in paged(
        out,
        "rds:DescribeDBInstances",
        rds.describe_db_instances,
        "DBInstances",
        "Marker",
        "Marker",
        **page,
    ):
        group = i.get("DBSubnetGroup") or {}
        attrs = keep(
            i,
            (
                "DBInstanceClass",
                "Engine",
                "LicenseModel",
                "MultiAZ",
                "AvailabilityZone",
                "SecondaryAvailabilityZone",
                "StorageType",
                "DBClusterIdentifier",
            ),
        )
        if group.get("DBSubnetGroupName"):
            attrs["DBSubnetGroupName"] = group["DBSubnetGroupName"]
        attrs["VpcSecurityGroupIds"] = _ids(i.get("VpcSecurityGroups"), "VpcSecurityGroupId")
        arn = i["DBInstanceArn"]
        out.nodes.append(
            _record(
                account_id,
                region,
                "rds_instance",
                arn,
                attrs,
                arn=arn,
                name=i.get("DBInstanceIdentifier"),
                az=i.get("AvailabilityZone"),
                vpc_id=group.get("VpcId"),
                tags=tags_of(i.get("TagList")),
            )
        )

    for c in paged(
        out,
        "rds:DescribeDBClusters",
        rds.describe_db_clusters,
        "DBClusters",
        "Marker",
        "Marker",
        **page,
    ):
        attrs = keep(
            c,
            (
                "Engine",
                "MultiAZ",
                "AvailabilityZones",
                "DBSubnetGroup",
                "StorageType",
                "DBClusterInstanceClass",
            ),
        )
        attrs["VpcSecurityGroupIds"] = _ids(c.get("VpcSecurityGroups"), "VpcSecurityGroupId")
        arn = c["DBClusterArn"]
        out.nodes.append(
            _record(
                account_id,
                region,
                "rds_cluster",
                arn,
                attrs,
                arn=arn,
                name=c.get("DBClusterIdentifier"),
                tags=tags_of(c.get("TagList")),
            )
        )

    for g in paged(
        out,
        "rds:DescribeDBSubnetGroups",
        rds.describe_db_subnet_groups,
        "DBSubnetGroups",
        "Marker",
        "Marker",
        **page,
    ):
        arn = g["DBSubnetGroupArn"]
        out.nodes.append(
            _record(
                account_id,
                region,
                "db_subnet_group",
                arn,
                _subnets(g),
                arn=arn,
                name=g.get("DBSubnetGroupName"),
                vpc_id=g.get("VpcId"),
            )
        )


def _elasticache(cache: Any, out: Collected, account_id: str, region: str) -> None:
    page = {"MaxRecords": ELASTICACHE_MAX_RECORDS}
    for c in paged(
        out,
        "elasticache:DescribeCacheClusters",
        cache.describe_cache_clusters,
        "CacheClusters",
        "Marker",
        "Marker",
        **page,
    ):
        attrs = keep(
            c,
            (
                "CacheNodeType",
                "Engine",
                "PreferredAvailabilityZone",
                "CacheSubnetGroupName",
                "ReplicationGroupId",
            ),
        )
        attrs["SecurityGroupIds"] = _ids(c.get("SecurityGroups"), "SecurityGroupId")
        out.nodes.append(
            _record(
                account_id,
                region,
                "elasticache",
                c["ARN"],
                attrs,
                arn=c["ARN"],
                name=c.get("CacheClusterId"),
            )
        )

    for rg in paged(
        out,
        "elasticache:DescribeReplicationGroups",
        cache.describe_replication_groups,
        "ReplicationGroups",
        "Marker",
        "Marker",
        **page,
    ):
        attrs = keep(rg, ("CacheNodeType", "Engine", "MemberClusters"))
        zones = {
            m["PreferredAvailabilityZone"]
            for ng in rg.get("NodeGroups", [])
            for m in ng.get("NodeGroupMembers", [])
            if m.get("PreferredAvailabilityZone")
        }
        attrs["AvailabilityZones"] = sorted(zones)
        out.nodes.append(
            _record(
                account_id,
                region,
                "elasticache",
                rg["ARN"],
                attrs,
                arn=rg["ARN"],
                name=rg.get("ReplicationGroupId"),
            )
        )

    for s in paged(
        out,
        "elasticache:DescribeServerlessCaches",
        cache.describe_serverless_caches,
        "ServerlessCaches",
        "NextToken",
        "NextToken",
        MaxResults=ELASTICACHE_SERVERLESS_MAX,
    ):
        attrs = keep(s, ("Engine", "SubnetIds", "SecurityGroupIds"))
        out.nodes.append(
            _record(
                account_id,
                region,
                "elasticache",
                s["ARN"],
                attrs,
                arn=s["ARN"],
                name=s.get("ServerlessCacheName"),
            )
        )

    for g in paged(
        out,
        "elasticache:DescribeCacheSubnetGroups",
        cache.describe_cache_subnet_groups,
        "CacheSubnetGroups",
        "Marker",
        "Marker",
        **page,
    ):
        out.nodes.append(
            _record(
                account_id,
                region,
                "cache_subnet_group",
                g["ARN"],
                _subnets(g),
                arn=g["ARN"],
                name=g.get("CacheSubnetGroupName"),
                vpc_id=g.get("VpcId"),
            )
        )


def _index(index: dict[str, Any]) -> dict[str, Any]:
    return keep(index, ("IndexName", "IndexSizeBytes"))


def _dynamodb(ddb: Any, out: Collected, account_id: str, region: str) -> None:
    names: list[Any] = paged(
        out,
        "dynamodb:ListTables",
        ddb.list_tables,
        "TableNames",
        "ExclusiveStartTableName",
        "LastEvaluatedTableName",
        Limit=DYNAMODB_LIST_LIMIT,
    )
    if len(names) > MAX_TABLES_PER_REGION:
        out.record("dynamodb:DescribeTable", "error")
        names = names[:MAX_TABLES_PER_REGION]
    for name in names:
        resp = single(out, "dynamodb:DescribeTable", ddb.describe_table, TableName=name)
        table = (resp or {}).get("Table") or {}
        # The ARN the API returns; built only when the call failed.
        arn = table.get("TableArn") or (
            f"arn:{partition_for(region)}:dynamodb:{region}:{account_id}:table/{name}"
        )
        attrs = keep(table, ("TableSizeBytes", "LatestStreamArn"))
        mode = (table.get("BillingModeSummary") or {}).get("BillingMode")
        if mode:
            attrs["BillingMode"] = mode
        # The capacity units tell the mode when the summary is absent (``joined.ddb_mode``).
        throughput = table.get("ProvisionedThroughput") or {}
        for unit in ("ReadCapacityUnits", "WriteCapacityUnits"):
            if isinstance(throughput.get(unit), int):
                attrs[unit] = throughput[unit]
        for key in ("GlobalSecondaryIndexes", "LocalSecondaryIndexes"):
            if table.get(key):
                attrs[key] = [_index(x) for x in table[key]]
        out.nodes.append(
            _record(account_id, region, "dynamodb_table", arn, attrs, arn=arn, name=name)
        )
    skip_children(out, ["dynamodb:ListTables"], ["dynamodb:DescribeTable"])


def _redrive(raw: Any) -> dict[str, Any] | None:
    """The dead-letter edge from the policy JSON string, and nothing else in it."""
    try:
        policy = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(policy, dict):
        return None
    return keep(policy, ("deadLetterTargetArn", "maxReceiveCount")) or None


def _sqs(sqs: Any, out: Collected, account_id: str, region: str) -> None:
    urls: list[Any] = paged(
        out,
        "sqs:ListQueues",
        sqs.list_queues,
        "QueueUrls",
        "NextToken",
        "NextToken",
        MaxResults=SQS_LIST_MAX,
    )
    if len(urls) > MAX_QUEUES_PER_REGION:
        out.record("sqs:GetQueueAttributes", "error")
        urls = urls[:MAX_QUEUES_PER_REGION]
    for url in urls:
        name = str(url).rstrip("/").rsplit("/", 1)[-1]
        resp = single(
            out,
            "sqs:GetQueueAttributes",
            sqs.get_queue_attributes,
            QueueUrl=url,
            AttributeNames=["QueueArn", "RedrivePolicy", "CreatedTimestamp"],
        )
        got = (resp or {}).get("Attributes") or {}
        arn = got.get("QueueArn") or f"arn:{partition_for(region)}:sqs:{region}:{account_id}:{name}"
        attrs = keep(got, ("QueueArn", "CreatedTimestamp"))
        redrive = _redrive(got.get("RedrivePolicy"))
        if redrive:
            attrs["RedrivePolicy"] = redrive
        out.nodes.append(_record(account_id, region, "sqs_queue", arn, attrs, arn=arn, name=name))
    skip_children(out, ["sqs:ListQueues"], ["sqs:GetQueueAttributes"])


def _sns(sns: Any, out: Collected, account_id: str, region: str) -> None:
    for t in paged(out, "sns:ListTopics", sns.list_topics, "Topics", "NextToken", "NextToken"):
        arn = t["TopicArn"]
        name = arn.rsplit(":", 1)[-1]
        out.nodes.append(_record(account_id, region, "sns_topic", arn, {}, arn=arn, name=name))


def _apigateway(client: Any, out: Collected, account_id: str, region: str) -> None:
    for api in paged(
        out,
        APIGATEWAY_ACTION,
        client.get_rest_apis,
        "items",
        "position",
        "position",
        limit=APIGATEWAY_LIMIT,
    ):
        cfg = api.get("endpointConfiguration") or {}
        attrs = {"endpointConfiguration": keep(cfg, ("types", "vpcEndpointIds"))}
        attrs.update(keep(api, ("createdDate",)))
        out.nodes.append(
            _record(
                account_id,
                region,
                "apigw_rest",
                api["id"],
                attrs,
                arn=f"arn:{partition_for(region)}:apigateway:{region}::/restapis/{api['id']}",
                name=api.get("name"),
                tags=dict(api.get("tags") or {}),
            )
        )
    for link in paged(
        out,
        APIGATEWAY_ACTION,
        client.get_vpc_links,
        "items",
        "position",
        "position",
        limit=APIGATEWAY_LIMIT,
    ):
        link_attrs: dict[str, Any] = {"LinkType": "apigw_vpc_link"}
        link_attrs.update(keep(link, ("status", "targetArns")))
        out.nodes.append(
            _record(
                account_id,
                region,
                "other",
                link["id"],
                link_attrs,
                arn=f"arn:{partition_for(region)}:apigateway:{region}::/vpclinks/{link['id']}",
                name=link.get("name"),
                tags=dict(link.get("tags") or {}),
            )
        )


def _apigatewayv2(client: Any, out: Collected, account_id: str, region: str) -> None:
    for api in paged(out, APIGATEWAY_ACTION, client.get_apis, "Items", "NextToken", "NextToken"):
        kind = "apigw_http" if api.get("ProtocolType") == "HTTP" else "other"
        out.nodes.append(
            _record(
                account_id,
                region,
                kind,
                api["ApiId"],
                keep(api, ("ProtocolType",)),
                arn=f"arn:{partition_for(region)}:apigateway:{region}::/apis/{api['ApiId']}",
                name=api.get("Name"),
                tags=dict(api.get("Tags") or {}),
            )
        )


def collect(clients: Mapping[str, Any], *, account_id: str, region: str) -> Collected:
    out = Collected()
    steps = {
        "rds": _rds,
        "elasticache": _elasticache,
        "dynamodb": _dynamodb,
        "sqs": _sqs,
        "sns": _sns,
    }
    for service, step in steps.items():
        client = clients.get(service)
        if client is None:
            for op in CALLS[service]:
                out.record(f"{service}:{op}", "not_called")
            continue
        step(client, out, account_id, region)
    # One IAM action (apigateway:GET) covers all three list calls; a missing client is
    # "not_called" and the worst verdict across them is kept.
    for service, step in (("apigateway", _apigateway), ("apigatewayv2", _apigatewayv2)):
        client = clients.get(service)
        if client is None:
            out.record(APIGATEWAY_ACTION, "not_called")
        else:
            step(client, out, account_id, region)
    return out
