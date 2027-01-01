"""Data store and serverless collectors against Stubber clients with documented response shapes."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

import pytest
from botocore.stub import Stubber
from costmap_stub import load, stubbed

from cloudoptics.costmap import model
from cloudoptics.costmap.collectors import data
from cloudoptics.costmap.model import Collected, MapNodeRecord

ACCOUNT = "111122223333"
REGION = "us-east-1"
SERVICES = ("rds", "elasticache", "dynamodb", "sqs", "sns", "apigateway", "apigatewayv2")
ORDERS_URL = f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/orders"
DLQ_URL = f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/orders-dlq"
#: DEMAND-RECREATE: with the queue's creation time ("CreatedTimestamp - Returns the time when the
#: queue was created in seconds (epoch time)", SQS API Reference, GetQueueAttributes, read 1 Jan
#: 2027), in the same one call per queue.
QUEUE_ATTRS = ["QueueArn", "RedrivePolicy", "CreatedTimestamp"]


class Rig:
    """Stubbed clients for some services; the ``with`` block activates and then checks them all."""

    def __init__(self, *services: str, region: str = REGION) -> None:
        self.region = region
        self.clients: dict[str, Any] = {}
        self.stubbers: dict[str, Stubber] = {}
        for service in services:
            self.clients[service], self.stubbers[service] = stubbed(service, region)

    def __enter__(self) -> Rig:
        for stubber in self.stubbers.values():
            stubber.activate()
        return self

    def __exit__(self, *exc: object) -> None:
        for stubber in self.stubbers.values():
            stubber.deactivate()
        if exc[0] is None:
            for stubber in self.stubbers.values():
                stubber.assert_no_pending_responses()

    def add(self, service: str, method: str, response: dict[str, Any], **params: Any) -> None:
        self.stubbers[service].add_response(method, response, params)

    def collect(self) -> Collected:
        return data.collect(self.clients, account_id=ACCOUNT, region=self.region)


def rds_rig(
    instances: dict[str, Any] | None = None,
    clusters: dict[str, Any] | None = None,
    subnets: dict[str, Any] | None = None,
) -> Rig:
    rig = Rig("rds")
    rig.add(
        "rds",
        "describe_db_instances",
        instances or load("rds_describe_db_instances"),
        MaxRecords=100,
    )
    rig.add(
        "rds", "describe_db_clusters", clusters or load("rds_describe_db_clusters"), MaxRecords=100
    )
    rig.add(
        "rds",
        "describe_db_subnet_groups",
        subnets or load("rds_describe_db_subnet_groups"),
        MaxRecords=100,
    )
    return rig


def elasticache_rig() -> Rig:
    rig = Rig("elasticache")
    rig.add(
        "elasticache",
        "describe_cache_clusters",
        load("elasticache_describe_cache_clusters"),
        MaxRecords=100,
    )
    rig.add(
        "elasticache",
        "describe_replication_groups",
        load("elasticache_describe_replication_groups"),
        MaxRecords=100,
    )
    rig.add(
        "elasticache",
        "describe_serverless_caches",
        load("elasticache_describe_serverless_caches"),
        MaxResults=50,
    )
    rig.add(
        "elasticache",
        "describe_cache_subnet_groups",
        load("elasticache_describe_cache_subnet_groups"),
        MaxRecords=100,
    )
    return rig  # fmt: skip


def dynamodb_rig() -> Rig:
    rig = Rig("dynamodb")
    rig.add("dynamodb", "list_tables", load("dynamodb_list_tables"), Limit=100)
    rig.add("dynamodb", "describe_table", load("dynamodb_describe_table"), TableName="Music")
    rig.add(
        "dynamodb", "describe_table", load("dynamodb_describe_table_on_demand"), TableName="Orders"
    )
    return rig


def sqs_rig() -> Rig:
    rig = Rig("sqs")
    rig.add("sqs", "list_queues", load("sqs_list_queues"), MaxResults=1000)
    rig.add(
        "sqs",
        "get_queue_attributes",
        load("sqs_get_queue_attributes"),
        QueueUrl=ORDERS_URL,
        AttributeNames=QUEUE_ATTRS,
    )
    rig.add(
        "sqs",
        "get_queue_attributes",
        load("sqs_get_queue_attributes_plain"),
        QueueUrl=DLQ_URL,
        AttributeNames=QUEUE_ATTRS,
    )
    return rig  # fmt: skip


def apigw_rig() -> Rig:
    rig = Rig("apigateway", "apigatewayv2")
    rig.add("apigateway", "get_rest_apis", load("apigateway_get_rest_apis"), limit=500)
    rig.add("apigateway", "get_vpc_links", load("apigateway_get_vpc_links"), limit=500)
    rig.add("apigatewayv2", "get_apis", load("apigatewayv2_get_apis"))
    return rig


def by_kind(out: Collected, kind: str) -> list[MapNodeRecord]:
    return [n for n in out.nodes if n.kind == kind]


def one(out: Collected, name: str) -> MapNodeRecord:
    return next(n for n in out.nodes if n.name == name)


def calls_of(out: Collected, prefix: str) -> dict[str, str]:
    return {a: c for a, c in out.calls.items() if a.startswith(prefix)}


def arn(service: str, resource: str) -> str:
    return f"arn:aws:{service}:{REGION}:{ACCOUNT}:{resource}"


def test_rds_drops_master_username() -> None:
    with rds_rig() as rig:
        out = rig.collect()
    inst = one(out, "mydbinstance")
    assert "MasterUsername" not in inst.attrs
    assert inst.kind == "rds_instance" and inst.kind in model.KINDS
    # Exactly the ADR-023 s1 RDS row; nothing else, whatever the response carried.
    assert set(inst.attrs) == {
        "DBInstanceClass", "Engine", "LicenseModel", "MultiAZ", "AvailabilityZone",
        "SecondaryAvailabilityZone", "StorageType", "DBSubnetGroupName", "VpcSecurityGroupIds",
    }  # fmt: skip
    assert inst.attrs == {
        "DBInstanceClass": "db.m6g.large",
        "Engine": "mysql",
        # Plan Task 25: an RDS reservation's licence is compared with it (carries_over).
        "LicenseModel": "general-public-license",
        "MultiAZ": True,
        "AvailabilityZone": "us-east-1a",
        "SecondaryAvailabilityZone": "us-east-1b",
        "StorageType": "gp3",
        "DBSubnetGroupName": "my-subnet-group",
        "VpcSecurityGroupIds": ["sg-0123456789abcdef0", "sg-0fedcba9876543210"],
    }
    assert (inst.native_id, inst.arn) == (arn("rds", "db:mydbinstance"),) * 2
    assert inst.node_id == f"{ACCOUNT}:{REGION}:{inst.native_id}"
    assert (inst.az, inst.vpc_id) == ("us-east-1a", "vpc-0ee975135dEXAMPLE")
    assert inst.tags == {"Name": "orders-db", "env": "prod"}
    # Never the endpoint, database name, secret, key or parameter group (S13).
    text = json.dumps([n.attrs for n in out.nodes]) + repr([n.tags for n in out.nodes])
    for leaked in (
        "admin",
        "dbmaster",
        "rds.amazonaws.com",
        "appdb",
        "secretsmanager",
        "kms",
        "default.mysql",
    ):
        assert leaked not in text  # fmt: skip


def test_rds_instance_in_a_cluster_names_the_cluster() -> None:
    with rds_rig() as rig:
        out = rig.collect()
    writer = one(out, "aurora-writer")
    assert set(writer.attrs) == {
        "DBInstanceClass", "Engine", "MultiAZ", "AvailabilityZone", "StorageType",
        "VpcSecurityGroupIds", "DBClusterIdentifier",
    }  # fmt: skip
    assert writer.attrs["DBClusterIdentifier"] == "aurora-cluster"
    assert writer.attrs["MultiAZ"] is False  # False is kept: it is a real answer


def test_rds_cluster_and_subnet_groups() -> None:
    with rds_rig() as rig:
        out = rig.collect()
    cluster = one(out, "aurora-cluster")
    assert cluster.kind == "rds_cluster"
    assert cluster.attrs == {
        "Engine": "aurora-postgresql",
        "MultiAZ": True,
        "AvailabilityZones": ["us-east-1a", "us-east-1b", "us-east-1c"],
        "DBSubnetGroup": "my-subnet-group",
        "VpcSecurityGroupIds": ["sg-0123456789abcdef0"],
        "StorageType": "aurora",
        "DBClusterInstanceClass": "db.r6g.large",
    }
    assert cluster.arn == arn("rds", "cluster:aurora-cluster")
    assert cluster.tags == {"Name": "app-cluster"}
    group = one(out, "my-subnet-group")
    assert group.kind == "db_subnet_group" and group.vpc_id == "vpc-0ee975135dEXAMPLE"
    assert group.arn == arn("rds", "subgrp:my-subnet-group")
    assert group.attrs == {
        "Subnets": [
            {
                "SubnetIdentifier": f"subnet-0{x}EXAMPLE",
                "SubnetAvailabilityZone": {"Name": f"us-east-1{y}"},
            }
            for x, y in (("aaa1111", "a"), ("bbb2222", "b"))
        ]
    }
    text = json.dumps([n.attrs for n in out.nodes])
    for leaked in (
        "MasterUsername",
        "Endpoint",
        "DatabaseName",
        "MasterUserSecret",
        "rds.amazonaws.com",
    ):
        assert leaked not in text
    assert calls_of(out, "rds:") == {
        "rds:DescribeDBInstances": "ok",
        "rds:DescribeDBClusters": "ok",
        "rds:DescribeDBSubnetGroups": "ok",
    }  # tags come inline in TagList, so ListTagsForResource is never called


def test_paginates_rds_marker() -> None:
    inst = load("rds_describe_db_instances")["DBInstances"]
    rig = Rig("rds")
    rig.add(
        "rds",
        "describe_db_instances",
        {"DBInstances": inst[:1], "Marker": "page-2"},
        MaxRecords=100,
    )
    rig.add(
        "rds", "describe_db_instances", {"DBInstances": inst[1:]}, MaxRecords=100, Marker="page-2"
    )
    rig.add("rds", "describe_db_clusters", {"DBClusters": []}, MaxRecords=100)
    rig.add("rds", "describe_db_subnet_groups", {"DBSubnetGroups": []}, MaxRecords=100)
    with rig:
        out = rig.collect()
    assert [n.name for n in by_kind(out, "rds_instance")] == ["mydbinstance", "aurora-writer"]
    assert out.calls["rds:DescribeDBInstances"] == "ok"


def test_elasticache_clusters_replication_groups_and_serverless() -> None:
    with elasticache_rig() as rig:
        out = rig.collect()
    assert {n.kind for n in out.nodes} == {"elasticache", "cache_subnet_group"}
    redis = one(out, "my-redis-001")
    assert redis.attrs == {
        "CacheNodeType": "cache.t4g.small",
        "Engine": "redis",
        "PreferredAvailabilityZone": "us-east-1a",
        "CacheSubnetGroupName": "my-cache-subnets",
        "SecurityGroupIds": ["sg-0123456789abcdef0"],
        "ReplicationGroupId": "my-redis",
    }
    assert redis.arn == arn("elasticache", "cluster:my-redis-001")
    memcached = one(out, "sessions-memcached")
    assert set(memcached.attrs) == {
        "CacheNodeType", "Engine", "PreferredAvailabilityZone", "CacheSubnetGroupName",
        "SecurityGroupIds",
    }  # fmt: skip
    group = one(out, "my-redis")
    assert group.kind == "elasticache"
    assert group.arn == arn("elasticache", "replicationgroup:my-redis")
    assert group.attrs == {
        "CacheNodeType": "cache.t4g.small",
        "Engine": "redis",
        "MemberClusters": ["my-redis-001", "my-redis-002"],
        "AvailabilityZones": ["us-east-1a", "us-east-1b"],
    }
    serverless = one(out, "edge-cache")
    assert serverless.kind == "elasticache"
    assert serverless.arn == arn("elasticache", "serverlesscache:edge-cache")
    assert serverless.attrs == {
        "Engine": "valkey",
        "SubnetIds": ["subnet-0aaa1111EXAMPLE", "subnet-0bbb2222EXAMPLE"],
        "SecurityGroupIds": ["sg-0123456789abcdef0"],
    }
    sub = one(out, "my-cache-subnets")
    assert sub.kind == "cache_subnet_group" and sub.vpc_id == "vpc-0ee975135dEXAMPLE"
    assert set(sub.attrs) == {"Subnets"}
    text = json.dumps([n.attrs for n in out.nodes])
    for leaked in ("cache.amazonaws.com", "Endpoint", "AuthToken"):
        assert leaked not in text
    assert set(calls_of(out, "elasticache:").values()) == {"ok"}
    assert set(calls_of(out, "elasticache:")) == {
        "elasticache:DescribeCacheClusters",
        "elasticache:DescribeReplicationGroups",
        "elasticache:DescribeServerlessCaches",
        "elasticache:DescribeCacheSubnetGroups",
    }


def test_dynamodb_keeps_billing_mode_size_indexes_stream() -> None:
    with dynamodb_rig() as rig:
        out = rig.collect()
    music = one(out, "Music")
    assert music.kind == "dynamodb_table"
    assert music.arn == arn("dynamodb", "table/Music") == music.native_id
    assert music.attrs == {
        "BillingMode": "PROVISIONED",
        "ReadCapacityUnits": 5,
        "WriteCapacityUnits": 5,
        "TableSizeBytes": 2048,
        "GlobalSecondaryIndexes": [{"IndexName": "GenreIndex", "IndexSizeBytes": 512}],
        "LocalSecondaryIndexes": [{"IndexName": "TitleIndex", "IndexSizeBytes": 256}],
        "LatestStreamArn": arn("dynamodb", "table/Music/stream/2026-12-15T10:00:00.000"),
    }
    orders = one(out, "Orders")
    assert orders.attrs == {
        "BillingMode": "PAY_PER_REQUEST",
        "ReadCapacityUnits": 0,
        "WriteCapacityUnits": 0,
        "TableSizeBytes": 10485760,
    }
    text = json.dumps([n.attrs for n in out.nodes])
    for leaked in ("AttributeName", "KeySchema", "ItemCount", "KeyType"):
        assert leaked not in text
    assert calls_of(out, "dynamodb:") == {
        "dynamodb:ListTables": "ok",
        "dynamodb:DescribeTable": "ok",
    }


def test_sqs_requests_only_arn_redrive_and_creation_time() -> None:
    # Stubber expected_params pins AttributeNames to exactly these three, never "All".
    with sqs_rig() as rig:
        out = rig.collect()
    orders = one(out, "orders")
    assert orders.kind == "sqs_queue"
    assert orders.native_id == orders.arn == arn("sqs", "orders")
    assert orders.attrs == {
        "QueueArn": arn("sqs", "orders"),
        "RedrivePolicy": {"deadLetterTargetArn": arn("sqs", "orders-dlq"), "maxReceiveCount": 5},
        "CreatedTimestamp": "1763113500",
    }
    dlq = one(out, "orders-dlq")
    assert dlq.attrs == {"QueueArn": arn("sqs", "orders-dlq"), "CreatedTimestamp": "1763113560"}
    assert calls_of(out, "sqs:") == {"sqs:ListQueues": "ok", "sqs:GetQueueAttributes": "ok"}
    assert ORDERS_URL not in json.dumps([n.attrs for n in out.nodes])


def test_sqs_attributes_that_were_not_asked_for_are_dropped() -> None:
    reply = {
        "Attributes": {
            "QueueArn": arn("sqs", "orders"),
            "RedrivePolicy": json.dumps(
                {
                    "deadLetterTargetArn": arn("sqs", "orders-dlq"),
                    "maxReceiveCount": 3,
                    "other": "x",
                }
            ),
            "Policy": '{"secret": "value"}',
        }
    }
    rig = Rig("sqs")
    rig.add("sqs", "list_queues", {"QueueUrls": [ORDERS_URL]}, MaxResults=1000)
    rig.add("sqs", "get_queue_attributes", reply, QueueUrl=ORDERS_URL, AttributeNames=QUEUE_ATTRS)
    with rig:
        out = rig.collect()
    assert out.nodes[0].attrs["RedrivePolicy"] == {
        "deadLetterTargetArn": arn("sqs", "orders-dlq"),
        "maxReceiveCount": 3,
    }
    assert "Policy" not in out.nodes[0].attrs


def test_sqs_queue_attribute_read_is_bounded() -> None:
    assert data.MAX_QUEUES_PER_REGION == 1000


def test_sqs_reads_at_most_the_bound_and_records_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(data, "MAX_QUEUES_PER_REGION", 1)
    rig = Rig("sqs")
    rig.add("sqs", "list_queues", load("sqs_list_queues"), MaxResults=1000)
    # Only one GetQueueAttributes is queued: a second call would fail the Stubber.
    rig.add(
        "sqs",
        "get_queue_attributes",
        load("sqs_get_queue_attributes"),
        QueueUrl=ORDERS_URL,
        AttributeNames=QUEUE_ATTRS,
    )
    with rig:
        out = rig.collect()
    assert out.calls["sqs:ListQueues"] == "ok"
    assert out.calls["sqs:GetQueueAttributes"] == "error"
    assert [n.name for n in out.nodes] == ["orders"]
    assert out.nodes[0].attrs["QueueArn"] == arn("sqs", "orders")


def test_sqs_denied_attributes_keep_the_queue_without_detail() -> None:
    rig = Rig("sqs")
    rig.add("sqs", "list_queues", {"QueueUrls": [ORDERS_URL]}, MaxResults=1000)
    rig.stubbers["sqs"].add_client_error(
        "get_queue_attributes",
        "AccessDenied",
        expected_params={"QueueUrl": ORDERS_URL, "AttributeNames": QUEUE_ATTRS},
    )
    with rig:
        out = rig.collect()
    assert out.calls["sqs:GetQueueAttributes"] == "denied"
    assert [(n.name, n.attrs) for n in out.nodes] == [("orders", {})]
    assert out.nodes[0].native_id == arn("sqs", "orders")


def test_sns_topics_only() -> None:
    rig = Rig("sns")
    rig.add("sns", "list_topics", load("sns_list_topics"))
    with rig:
        out = rig.collect()
    assert {n.kind for n in out.nodes} == {"sns_topic"}
    topic = one(out, "order-events")
    assert topic.native_id == topic.arn == arn("sns", "order-events")
    assert all(n.attrs == {} for n in out.nodes)
    # Subscriptions are never listed (ADR-023 Q2): the only SNS call made is ListTopics.
    assert out.calls["sns:ListTopics"] == "ok"
    assert not [a for a in out.calls if a.startswith("sns:") and a != "sns:ListTopics"]


def test_sns_list_subscriptions_is_rejected_by_the_allow_list_hook() -> None:
    sns, _ = stubbed("sns")
    with pytest.raises(AssertionError, match="not a map operation"):
        sns.list_subscriptions()


def test_apigateway_list_paths_only() -> None:
    with apigw_rig() as rig:
        out = rig.collect()
    rest = one(out, "orders-api")
    assert rest.kind == "apigw_rest" and rest.native_id == "a1b2c3d4e5"
    assert rest.arn == f"arn:aws:apigateway:{REGION}::/restapis/a1b2c3d4e5"
    # DEMAND-RECREATE: the API's creation time, from the same GetRestApis call ("createdDate:
    # The timestamp when the API was created", API Gateway REST API Reference, read 1 Jan 2027).
    assert rest.attrs == {
        "endpointConfiguration": {"types": ["REGIONAL"]},
        "createdDate": "2026-11-02T09:00:00Z",
    }
    assert rest.tags == {"Name": "orders-rest"}
    private = one(out, "internal-api")
    assert private.attrs == {
        "endpointConfiguration": {
            "types": ["PRIVATE"],
            "vpcEndpointIds": ["vpce-0123456789abcdef0"],
        }
    }
    http = one(out, "orders-http")
    assert http.kind == "apigw_http" and http.native_id == "h1t2t3p4ex"
    assert http.arn == f"arn:aws:apigateway:{REGION}::/apis/h1t2t3p4ex"
    assert http.attrs == {"ProtocolType": "HTTP"}
    ws = one(out, "chat-ws")
    assert ws.kind == "other" and ws.attrs == {"ProtocolType": "WEBSOCKET"}
    link = one(out, "to-nlb")
    assert link.kind == "other" and link.native_id == "vl1234"
    assert link.attrs == {
        "LinkType": "apigw_vpc_link",
        "status": "AVAILABLE",
        "targetArns": [arn("elasticloadbalancing", "loadbalancer/net/orders-nlb/0123456789abcdef")],
    }
    text = json.dumps([n.attrs for n in out.nodes])
    for leaked in ("policy", "description", "execute-api", "CorsConfiguration", "Origins"):
        assert leaked not in text
    assert calls_of(out, "apigateway:") == {"apigateway:GET": "ok"}


def test_apigateway_api_keys_call_is_rejected_by_the_allow_list_hook() -> None:
    client, _ = stubbed("apigateway")
    with pytest.raises(AssertionError, match="not a map operation"):
        client.get_api_keys(includeValues=True)


def test_apigateway_follows_position_token() -> None:
    items = load("apigateway_get_rest_apis")["items"]
    rig = Rig("apigateway", "apigatewayv2")
    rig.add("apigateway", "get_rest_apis", {"items": items[:1], "position": "p2"}, limit=500)
    rig.add("apigateway", "get_rest_apis", {"items": items[1:]}, limit=500, position="p2")
    rig.add("apigateway", "get_vpc_links", {"items": []}, limit=500)
    rig.add("apigatewayv2", "get_apis", {"Items": []})
    with rig:
        out = rig.collect()
    assert [n.name for n in by_kind(out, "apigw_rest")] == ["orders-api", "internal-api"]


def test_apigatewayv2_sends_no_page_size_and_follows_next_token() -> None:
    """GET /v2/apis documents no default or maximum for maxResults, so none is sent (Stubber
    checks the exact parameters) and the pages are joined by NextToken alone."""
    items = load("apigatewayv2_get_apis")["Items"]
    rig = Rig("apigateway", "apigatewayv2")
    rig.add("apigateway", "get_rest_apis", {"items": []}, limit=500)
    rig.add("apigateway", "get_vpc_links", {"items": []}, limit=500)
    rig.add("apigatewayv2", "get_apis", {"Items": items[:1], "NextToken": "n2"})
    rig.add("apigatewayv2", "get_apis", {"Items": items[1:]}, NextToken="n2")
    with rig:
        out = rig.collect()
    assert [n.native_id for n in out.nodes] == ["h1t2t3p4ex", "w5s6o7c8ke"]
    assert out.calls[data.APIGATEWAY_ACTION] == "ok"


def test_collect_with_every_client_is_one_region_of_everything() -> None:
    rigs = [rds_rig(), elasticache_rig(), dynamodb_rig(), sqs_rig(), apigw_rig()]
    sns = Rig("sns")
    sns.add("sns", "list_topics", load("sns_list_topics"))
    rigs.append(sns)
    clients: dict[str, Any] = {}
    for rig in rigs:
        clients.update(rig.clients)
    assert set(clients) == set(SERVICES)
    stack = _enter(rigs)
    try:
        out = data.collect(clients, account_id=ACCOUNT, region=REGION)
    finally:
        _exit(stack)
    assert {n.kind for n in out.nodes} <= model.KINDS
    assert all(n.account_id == ACCOUNT and n.region == REGION for n in out.nodes)
    assert len({n.node_id for n in out.nodes}) == len(out.nodes)
    assert set(out.calls.values()) == {"ok"}


def _enter(rigs: Iterable[Rig]) -> list[Rig]:
    return [rig.__enter__() for rig in rigs]


def _exit(rigs: Iterable[Rig]) -> None:
    for rig in rigs:
        rig.__exit__(None, None, None)


def test_missing_clients_are_not_called() -> None:
    sns = Rig("sns")
    sns.add("sns", "list_topics", load("sns_list_topics"))
    with sns:
        out = sns.collect()
    assert out.calls == {
        "rds:DescribeDBInstances": "not_called",
        "rds:DescribeDBClusters": "not_called",
        "rds:DescribeDBSubnetGroups": "not_called",
        "elasticache:DescribeCacheClusters": "not_called",
        "elasticache:DescribeReplicationGroups": "not_called",
        "elasticache:DescribeServerlessCaches": "not_called",
        "elasticache:DescribeCacheSubnetGroups": "not_called",
        "dynamodb:ListTables": "not_called",
        "dynamodb:DescribeTable": "not_called",
        "sqs:ListQueues": "not_called",
        "sqs:GetQueueAttributes": "not_called",
        "sns:ListTopics": "ok",
        "apigateway:GET": "not_called",
    }


def test_children_not_called_when_the_list_call_fails() -> None:
    rig = Rig("dynamodb", "sqs")
    rig.stubbers["dynamodb"].add_client_error(
        "list_tables", "AccessDeniedException", expected_params={"Limit": 100}
    )
    rig.stubbers["sqs"].add_client_error(
        "list_queues", "AccessDenied", expected_params={"MaxResults": 1000}
    )
    with rig:
        out = rig.collect()
    assert out.calls["dynamodb:ListTables"] == "denied"
    assert out.calls["dynamodb:DescribeTable"] == "not_called"
    assert out.calls["sqs:ListQueues"] == "denied"
    assert out.calls["sqs:GetQueueAttributes"] == "not_called"


def test_a_denied_service_does_not_stop_the_others() -> None:
    rig = Rig("rds", "sns")
    rig.stubbers["rds"].add_client_error(
        "describe_db_instances", "AccessDenied", expected_params={"MaxRecords": 100}
    )
    rig.add("rds", "describe_db_clusters", load("rds_describe_db_clusters"), MaxRecords=100)
    rig.add(
        "rds", "describe_db_subnet_groups", load("rds_describe_db_subnet_groups"), MaxRecords=100
    )
    rig.add("sns", "list_topics", load("sns_list_topics"))
    with rig:
        out = rig.collect()
    assert out.calls["rds:DescribeDBInstances"] == "denied"
    assert by_kind(out, "rds_cluster") and by_kind(out, "sns_topic")
    assert not by_kind(out, "rds_instance")


def test_dynamodb_describe_table_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    assert data.MAX_TABLES_PER_REGION == 1000
    monkeypatch.setattr(data, "MAX_TABLES_PER_REGION", 1)
    rig = Rig("dynamodb")
    rig.add("dynamodb", "list_tables", load("dynamodb_list_tables"), Limit=100)
    # One DescribeTable only: a second call would fail the Stubber.
    rig.add("dynamodb", "describe_table", load("dynamodb_describe_table"), TableName="Music")
    with rig:
        out = rig.collect()
    assert out.calls["dynamodb:ListTables"] == "ok"
    assert out.calls["dynamodb:DescribeTable"] == "error"
    assert [n.name for n in out.nodes] == ["Music"]


@pytest.mark.parametrize(
    ("region", "partition"),
    [
        ("us-east-1", "aws"),
        ("eu-west-2", "aws"),
        ("cn-north-1", "aws-cn"),
        ("cn-northwest-1", "aws-cn"),
        ("us-gov-west-1", "aws-us-gov"),
    ],
)
def test_partition_for_region(region: str, partition: str) -> None:
    assert model.partition_for(region) == partition


@pytest.mark.parametrize(
    ("region", "partition"), [("cn-north-1", "aws-cn"), ("us-gov-west-1", "aws-us-gov")]
)
def test_built_arns_use_the_regions_partition(region: str, partition: str) -> None:
    rig = Rig("apigateway", "apigatewayv2", "dynamodb", "sqs", region=region)
    rig.add("apigateway", "get_rest_apis", {"items": [{"id": "a1", "name": "r"}]}, limit=500)
    rig.add("apigateway", "get_vpc_links", {"items": [{"id": "v1", "name": "l"}]}, limit=500)
    rig.add(
        "apigatewayv2",
        "get_apis",
        {
            "Items": [
                {
                    "ApiId": "h1",
                    "Name": "h",
                    "ProtocolType": "HTTP",
                    "RouteSelectionExpression": "$request.method $request.path",
                }
            ]
        },
    )
    rig.add("dynamodb", "list_tables", {"TableNames": ["Tbl"]}, Limit=100)
    rig.stubbers["dynamodb"].add_client_error(
        "describe_table", "AccessDeniedException", expected_params={"TableName": "Tbl"}
    )
    url = f"https://sqs.{region}.amazonaws.com.cn/{ACCOUNT}/q"
    rig.add("sqs", "list_queues", {"QueueUrls": [url]}, MaxResults=1000)
    rig.stubbers["sqs"].add_client_error(
        "get_queue_attributes",
        "AccessDenied",
        expected_params={"QueueUrl": url, "AttributeNames": QUEUE_ATTRS},
    )
    with rig:
        out = rig.collect()
    arns = {n.name: n.arn for n in out.nodes}
    assert arns["r"] == f"arn:{partition}:apigateway:{region}::/restapis/a1"
    assert arns["l"] == f"arn:{partition}:apigateway:{region}::/vpclinks/v1"
    assert arns["h"] == f"arn:{partition}:apigateway:{region}::/apis/h1"
    # No ARN came back (calls were denied), so the fallback is built with the right partition.
    assert arns["Tbl"] == f"arn:{partition}:dynamodb:{region}:{ACCOUNT}:table/Tbl"
    assert arns["q"] == f"arn:{partition}:sqs:{region}:{ACCOUNT}:q"


def test_arns_returned_by_the_api_are_used_as_they_are() -> None:
    reply = load("dynamodb_describe_table")
    reply["Table"]["TableArn"] = "arn:aws-cn:dynamodb:cn-north-1:111122223333:table/Music"
    rig = Rig("dynamodb", "sqs")
    rig.add("dynamodb", "list_tables", {"TableNames": ["Music"]}, Limit=100)
    rig.add("dynamodb", "describe_table", reply, TableName="Music")
    rig.add("sqs", "list_queues", {"QueueUrls": [ORDERS_URL]}, MaxResults=1000)
    cn = "arn:aws-cn:sqs:cn-north-1:111122223333:orders"
    rig.add(
        "sqs", "get_queue_attributes", {"Attributes": {"QueueArn": cn}},
        QueueUrl=ORDERS_URL, AttributeNames=QUEUE_ATTRS,
    )  # fmt: skip
    with rig:
        out = rig.collect()
    assert {n.arn for n in out.nodes} == {
        "arn:aws-cn:dynamodb:cn-north-1:111122223333:table/Music",
        cn,
    }
    assert {n.native_id for n in out.nodes} == {n.arn for n in out.nodes}


def test_skip_children_lives_in_model() -> None:
    out = Collected()
    out.record("a:Parent", "denied")
    model.skip_children(out, ["a:Parent"], ["a:Child"])
    assert out.calls["a:Child"] == "not_called"
    ok = Collected()
    ok.record("a:Parent", "ok")
    model.skip_children(ok, ["a:Parent"], ["a:Child"])
    assert "a:Child" not in ok.calls
