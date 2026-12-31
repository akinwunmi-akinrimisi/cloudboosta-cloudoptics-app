"""Inventory scans: resources per account and region, access, deletions and jobs."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fake_aws import client_error
from httpx import AsyncClient
from test_ingestion import connected

from cloudoptics.connectors import service as connectors
from cloudoptics.inventory import scanner

LAUNCH = datetime(2026, 1, 5, tzinfo=UTC)


class FakeEc2:
    def __init__(self, region: str, world: "World") -> None:
        self.region = region
        self.world = world

    def describe_regions(self, **_: Any) -> dict[str, Any]:
        return {"Regions": [{"RegionName": r} for r in self.world.regions]}

    def describe_instances(self, **kw: Any) -> dict[str, Any]:
        # Two pages, to exercise NextToken.
        if "NextToken" not in kw:
            return {
                "Reservations": [
                    {
                        "Instances": [
                            {
                                "InstanceId": f"i-{self.region}-1",
                                "InstanceType": "t3.micro",
                                "State": {"Name": "stopped"},
                                "LaunchTime": LAUNCH,
                                "BlockDeviceMappings": [{"Ebs": {"VolumeId": "vol-attached"}}],
                                "Tags": [{"Key": "Name", "Value": "web"}],
                            }
                        ]
                    }
                ],
                "NextToken": "2",
            }
        return {"Reservations": []}

    def describe_volumes(self, **_: Any) -> dict[str, Any]:
        if self.region in self.world.broken_regions:
            raise client_error("RequestLimitExceeded")
        return {
            "Volumes": [
                {
                    "VolumeId": "vol-attached",
                    "VolumeType": "gp3",
                    "Size": 8,
                    "State": "in-use",
                    "Attachments": [{"InstanceId": f"i-{self.region}-1", "State": "attached"}],
                },
                {
                    "VolumeId": "vol-loose",
                    "VolumeType": "gp2",
                    "Size": 100,
                    "MultiAttachEnabled": False,
                    "State": "available",
                    "CreateTime": LAUNCH,
                    "Tags": [{"Key": "team", "Value": "data"}],
                },
            ][: self.world.volumes]
        }

    def describe_snapshots(self, **kw: Any) -> dict[str, Any]:
        assert kw["OwnerIds"] == ["self"]
        return {
            "Snapshots": [
                {
                    "SnapshotId": "snap-1",
                    "VolumeSize": 100,
                    "State": "completed",
                    "StartTime": LAUNCH,
                    "Description": "x" * 500,
                }
            ]
        }

    def describe_images(self, **kw: Any) -> dict[str, Any]:
        assert kw["Owners"] == ["self"]
        return {"Images": [{"BlockDeviceMappings": [{"Ebs": {"SnapshotId": "snap-ami"}}, {}]}]}

    def describe_addresses(self, **_: Any) -> dict[str, Any]:
        return {
            "Addresses": [
                {"AllocationId": "eipalloc-free", "PublicIp": "203.0.113.5", "Domain": "vpc"},
                {"AllocationId": "eipalloc-used", "PublicIp": "203.0.113.6", "AssociationId": "a"},
            ]
        }

    def describe_nat_gateways(self, **_: Any) -> dict[str, Any]:
        return {"NatGateways": self.world.nat_gateways}

    def describe_route_tables(self, **kw: Any) -> dict[str, Any]:
        self.world.route_table_calls.append(self.region)
        if self.world.route_tables_error:
            raise client_error(self.world.route_tables_error, "DescribeRouteTables")
        # Two pages, to exercise NextToken.
        pages = self.world.route_tables
        if "NextToken" not in kw:
            return {"RouteTables": pages[:1], "NextToken": "2"}
        return {"RouteTables": pages[1:]}


class FakeElbv2:
    def describe_load_balancers(self, **_: Any) -> dict[str, Any]:
        return {
            "LoadBalancers": [
                {
                    "LoadBalancerArn": "arn:lb/app/idle",
                    "LoadBalancerName": "idle",
                    "Type": "application",
                    "State": {"Code": "active"},
                }
            ]
        }

    def describe_target_groups(self, **_: Any) -> dict[str, Any]:
        return {"TargetGroups": [{"TargetGroupArn": "arn:tg/1"}]}

    def describe_target_health(self, **_: Any) -> dict[str, Any]:
        return {"TargetHealthDescriptions": [{"TargetHealth": {"State": "unhealthy"}}]}


class FakeElb:
    def describe_load_balancers(self, **_: Any) -> dict[str, Any]:
        return {
            "LoadBalancerDescriptions": [
                {"LoadBalancerName": "classic", "Instances": [{"InstanceId": "i-1"}]}
            ]
        }

    def describe_instance_health(self, **_: Any) -> dict[str, Any]:
        return {"InstanceStates": [{"State": "InService"}]}


class FakeRds:
    def describe_db_instances(self, **_: Any) -> dict[str, Any]:
        return {
            "DBInstances": [
                {
                    "DBInstanceIdentifier": "orders-db",
                    "DBInstanceArn": "arn:aws:rds:eu-west-1:1:db:orders-db",
                    "DBInstanceClass": "db.m5.large",
                    "DBInstanceStatus": "available",
                    "Engine": "postgres",
                    "MultiAZ": True,
                    "AllocatedStorage": 100,
                    "InstanceCreateTime": LAUNCH,
                    "TagList": [{"Key": "env", "Value": "prod"}],
                }
            ]
        }


class FakeCloudWatch:
    def __init__(self, region: str, world: "World") -> None:
        self.region = region
        self.world = world

    def get_metric_data(self, **kw: Any) -> dict[str, Any]:
        if self.region in self.world.broken_regions:
            raise client_error("Throttling")
        self.world.metric_calls.append(kw)
        results = []
        start = kw["StartTime"]
        hours = int((kw["EndTime"] - start).total_seconds() // 3600)
        for q in kw["MetricDataQueries"]:
            stat = q["MetricStat"]
            name = stat["Metric"]["MetricName"]
            value = self.world.metric_values.get(name, 1.0)
            stamps = [start + timedelta(hours=h) for h in range(hours)]
            results.append({"Id": q["Id"], "Timestamps": stamps, "Values": [value] * len(stamps)})
        # Two pages, to exercise NextToken.
        if "NextToken" not in kw:
            return {"MetricDataResults": results[:1], "NextToken": "2"}
        return {"MetricDataResults": results[1:]}


class FakeComputeOptimizer:
    def __init__(self, region: str, world: "World") -> None:
        self.region = region
        self.world = world

    def get_ec2_instance_recommendations(self, **_: Any) -> dict[str, Any]:
        if not self.world.optimizer:
            raise client_error("OptInRequiredException")
        return {
            "instanceRecommendations": [
                {
                    "instanceArn": f"arn:aws:ec2:{self.region}:1:instance/i-{self.region}-1",
                    "finding": self.world.optimizer,
                    "recommendationOptions": [
                        {"instanceType": "t3.nano", "performanceRisk": 1.0, "rank": 2},
                        {"instanceType": "t4g.nano", "performanceRisk": 1.5, "rank": 1},
                    ],
                }
            ]
        }


class World:
    def __init__(self) -> None:
        self.regions = ["eu-west-1", "af-south-1"]
        self.broken_regions: set[str] = set()
        self.no_access: set[str] = set()
        self.volumes = 2
        self.assumed: list[str] = []
        self.metric_calls: list[dict[str, Any]] = []
        self.metric_values: dict[str, float] = {}
        self.optimizer: str | None = None
        self.nat_gateways: list[dict[str, Any]] = []
        self.route_tables: list[dict[str, Any]] = []
        self.route_tables_error: str | None = None
        self.route_table_calls: list[str] = []


class FakeSession:
    def __init__(self, world: World) -> None:
        self.world = world

    def client(self, service: str, region: str = "us-east-1") -> Any:
        return {
            "ec2": lambda: FakeEc2(region, self.world),
            "elbv2": FakeElbv2,
            "elb": FakeElb,
            "rds": FakeRds,
            "cloudwatch": lambda: FakeCloudWatch(region, self.world),
            "compute-optimizer": lambda: FakeComputeOptimizer(region, self.world),
        }[service]()


class FakeFactory:
    def __init__(self, world: World) -> None:
        self.world = world

    def assume(self, role_arn: str, external_id: str, name: str, **_: Any) -> FakeSession:
        account = role_arn.split(":")[4]
        self.world.assumed.append(role_arn)
        assert role_arn.endswith(":role/CloudopticsResourceReadOnly")
        assert name.endswith(("-inventory", "-metrics"))
        if account in self.world.no_access:
            raise client_error("AccessDenied", "AssumeRole")
        return FakeSession(self.world)


@pytest.fixture
def world():  # type: ignore[no-untyped-def]
    w = World()
    connectors.set_session_factory(FakeFactory(w))
    yield w
    connectors.set_session_factory(None)


async def setup(client: AsyncClient, login, owner_sql) -> tuple[str, str, str, dict[str, str]]:  # type: ignore[no-untyped-def]
    tenant, connection, headers = await connected(client, login, owner_sql)
    account = owner_sql(
        "SELECT provider_account_id FROM cloud_connection WHERE id = %s", connection
    )[0][0]
    owner_sql(
        "INSERT INTO cloud_account (id, tenant_id, "
        "connection_id, provider_account_id, account_type) "
        "VALUES (gen_random_uuid(), %s, %s, %s, 'standalone'), "
        "(gen_random_uuid(), %s, %s, '555555555555', 'member')",
        tenant,
        connection,
        account,
        tenant,
        connection,
    )
    return tenant, connection, str(account), headers


async def test_scan_stores_resources_and_access(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, account, headers = await setup(client, login, owner_sql)
    world.no_access = {"555555555555"}
    tid, cid = uuid.UUID(tenant), uuid.UUID(connection)

    assert await scanner.scan_connection(tid, cid) == "succeeded"
    rows = owner_sql(
        "SELECT region_id, resource_type, resource_id, name, state FROM resource "
        "WHERE connection_id = %s AND provider_account_id = %s AND region_id = 'eu-west-1' "
        'ORDER BY resource_id COLLATE "C"',
        connection,
        account,
    )
    assert rows == [
        ("eu-west-1", "elb", "classic", None, "active"),
        ("eu-west-1", "eip", "eipalloc-free", None, "unassociated"),
        ("eu-west-1", "eip", "eipalloc-used", None, "associated"),
        ("eu-west-1", "ec2_instance", "i-eu-west-1-1", "web", "stopped"),
        ("eu-west-1", "elb", "idle", None, "idle"),
        ("eu-west-1", "rds_instance", "orders-db", None, "available"),
        ("eu-west-1", "ebs_snapshot", "snap-1", None, "completed"),
        ("eu-west-1", "ebs_volume", "vol-attached", None, "in-use"),
        ("eu-west-1", "ebs_volume", "vol-loose", None, "available"),
    ]
    config = owner_sql(
        "SELECT config, tags FROM resource WHERE resource_id = 'vol-loose' "
        "AND region_id = 'eu-west-1' AND connection_id = %s",
        connection,
    )[0]
    assert config[0]["sizeGiB"] == 100 and config[0]["volumeType"] == "gp2"
    # Multi-Attach as DescribeVolumes gives it (R3c needs it to be False, not missing).
    assert config[0]["multiAttachEnabled"] is False
    assert config[1] == {"team": "data"}
    # Not in the answer (Volume.MultiAttachEnabled is "Required: No"): kept as unknown, never
    # as off, so R3c leaves the volume alone (review of #235: S4, mutant SC-1).
    attached = owner_sql(
        "SELECT config FROM resource WHERE resource_id = 'vol-attached' "
        "AND region_id = 'eu-west-1' AND connection_id = %s",
        connection,
    )[0][0]
    assert "multiAttachEnabled" in attached and attached["multiAttachEnabled"] is None
    lb = owner_sql(
        "SELECT config FROM resource WHERE resource_id = 'idle' AND region_id = 'eu-west-1' "
        "AND connection_id = %s",
        connection,
    )[0][0]
    assert (lb["targets"], lb["healthyTargets"]) == (1, 0)
    # Compute Optimizer is not turned on in this account: no findings, no failure.
    instance = owner_sql(
        "SELECT config FROM resource WHERE resource_id = 'i-eu-west-1-1' AND connection_id = %s",
        connection,
    )[0][0]
    assert "computeOptimizer" not in instance
    world.optimizer = "Overprovisioned"
    assert await scanner.scan_connection(tid, cid) == "succeeded"
    instance = owner_sql(
        "SELECT config FROM resource WHERE resource_id = 'i-eu-west-1-1' AND connection_id = %s",
        connection,
    )[0][0]
    assert instance["computeOptimizer"] == {
        "finding": "Overprovisioned",
        "options": [
            {"instanceType": "t4g.nano", "performanceRisk": 1.5, "rank": 1},
            {"instanceType": "t3.nano", "performanceRisk": 1.0, "rank": 2},
        ],
    }

    access = dict(
        owner_sql(
            "SELECT provider_account_id, resource_access FROM "
            "cloud_account WHERE connection_id = %s",
            connection,
        )
    )
    assert access == {account: True, "555555555555": False}

    body = (await client.get(f"/v1/tenants/{tenant}/resources/summary", headers=headers)).json()
    assert body["lastScanAt"] is not None
    assert {c["resourceType"]: c["count"] for c in body["counts"]} == {
        "ebs_snapshot": 2,
        "ebs_volume": 4,
        "ec2_instance": 2,
        "eip": 4,
        "elb": 4,
        "rds_instance": 2,
    }


async def test_rescan_marks_missing_resources_but_not_in_failed_regions(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, _, headers = await setup(client, login, owner_sql)
    world.no_access = {"555555555555"}
    tid, cid = uuid.UUID(tenant), uuid.UUID(connection)
    await scanner.scan_connection(tid, cid)

    world.volumes = 1  # vol-loose deleted everywhere ...
    world.broken_regions = {"af-south-1"}  # ... but af-south-1 fails to scan
    assert await scanner.scan_connection(tid, cid) == "partial"
    deleted = owner_sql(
        "SELECT region_id FROM resource WHERE connection_id = %s AND resource_id = 'vol-loose' "
        "AND deleted_at IS NOT NULL",
        connection,
    )
    assert deleted == [("eu-west-1",)]
    run = owner_sql(
        "SELECT status, error_code, error_detail FROM sync_run WHERE connection_id = %s "
        "AND job_type = 'inventory.scan' ORDER BY started_at DESC LIMIT 1",
        connection,
    )[0]
    assert run[0] == "partial"
    assert "af-south-1: RequestLimitExceeded" in run[2]
    body = (await client.get(f"/v1/tenants/{tenant}/resources/summary", headers=headers)).json()
    [last] = body["scans"]
    assert (last["connectionId"], last["status"]) == (connection, "partial")
    assert last["accountsWithAccess"] == 1 and last["accounts"] == 2
    assert any(e.endswith("af-south-1: RequestLimitExceeded") for e in last["errors"])

    # Seen again: no longer deleted.
    world.volumes, world.broken_regions = 2, set()
    await scanner.scan_connection(tid, cid)
    assert owner_sql(
        "SELECT count(*) FROM resource WHERE connection_id = %s AND deleted_at IS NOT NULL",
        connection,
    ) == [(0,)]


async def test_a_crashed_scan_is_recorded_as_failed(
    client: AsyncClient, login, owner_sql, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, connection, _, headers = await setup(client, login, owner_sql)

    def crash(aws: Any, account_id: str, progress: Any = None) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(scanner, "scan_account", crash)
    with pytest.raises(RuntimeError):
        await scanner.scan_connection(uuid.UUID(tenant), uuid.UUID(connection))
    body = (await client.get(f"/v1/tenants/{tenant}/resources/summary", headers=headers)).json()
    [last] = body["scans"]
    assert last["status"] == "failed" and last["errors"] == ["RuntimeError"]


@pytest.mark.parametrize("ours", ["renewal", "ExpiredToken", "InvalidClientTokenId"])
async def test_3a_3_our_own_credentials_failing_never_store_no_access(
    client: AsyncClient, login, owner_sql, world, ours: str
) -> None:
    """The scan job (every 12 hours, every workspace): the broker's renewal refused
    (``BrokerRenewalError`` keeps AWS's AccessDenied) or AWS answering about our own
    credentials says nothing about the customer's roles. The scan is recorded as failed and
    retried by the queue; every account keeps the access it had, never "no access" (#221
    review)."""
    from botocore.exceptions import ClientError

    from cloudoptics.connectors import aws

    tenant, connection, account, headers = await setup(client, login, owner_sql)
    world.no_access = {"555555555555"}
    tid, cid = uuid.UUID(tenant), uuid.UUID(connection)
    assert await scanner.scan_connection(tid, cid) == "succeeded"
    stored = (
        "SELECT provider_account_id, resource_access FROM cloud_account WHERE connection_id = %s"
    )
    assert dict(owner_sql(stored, connection)) == {account: True, "555555555555": False}

    class Ours:
        def assume(self, *_: Any, **__: Any) -> Any:
            if ours == "renewal":
                denied = client_error("AccessDenied", "AssumeRole")
                raise aws.BrokerRenewalError(denied.response, "AssumeRole")
            raise client_error(ours, "AssumeRole")

    connectors.set_session_factory(Ours())
    with pytest.raises(ClientError):
        await scanner.scan_connection(tid, cid)
    assert dict(owner_sql(stored, connection)) == {account: True, "555555555555": False}
    summary = (await client.get(f"/v1/tenants/{tenant}/resources/summary", headers=headers)).json()
    [last] = summary["scans"]
    assert last["status"] == "failed"


@pytest.mark.parametrize(("code", "http"), [("Throttling", 400), ("ServiceUnavailable", 503)])
async def test_3a_3_aws_saying_not_now_to_one_account_skips_only_that_account(
    client: AsyncClient, login, owner_sql, world, code: str, http: int
) -> None:
    """AWS answering "not now" to one account's AssumeRole (throttled, a server error) says
    nothing about that account's role: it keeps its stored access and resources, the run
    names it and is partial, and every other account's scan is stored as usual (ADR-029 §8;
    the #236 review's M2: before, the whole run failed and no account's results were kept)."""
    from botocore.exceptions import ClientError

    tenant, connection, account, headers = await setup(client, login, owner_sql)
    tid, cid = uuid.UUID(tenant), uuid.UUID(connection)
    assert await scanner.scan_connection(tid, cid) == "succeeded"
    access = (
        "SELECT provider_account_id, resource_access FROM cloud_account WHERE connection_id = %s"
    )
    held = (
        "SELECT provider_account_id, count(*) FROM resource WHERE connection_id = %s "
        "AND deleted_at IS NULL GROUP BY 1"
    )
    assert dict(owner_sql(access, connection)) == {account: True, "555555555555": True}
    before = dict(owner_sql(held, connection))
    assert before.get(account, 0) > 0
    # The answered account's resources must come from this run, not be left from the last.
    owner_sql(
        "DELETE FROM resource WHERE connection_id = %s AND provider_account_id = %s",
        connection,
        account,
    )
    factory = connectors.get_session_factory()
    real = factory.assume

    throttled = {"555555555555"}

    def assume(role_arn: str, *args: Any, **kwargs: Any) -> Any:
        if role_arn.split(":")[4] in throttled:
            raise ClientError(
                {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": http}},
                "AssumeRole",
            )
        return real(role_arn, *args, **kwargs)

    factory.assume = assume
    assert await scanner.scan_connection(tid, cid) == "partial"
    assert dict(owner_sql(access, connection)) == {account: True, "555555555555": True}
    assert dict(owner_sql(held, connection)) == before
    summary = (await client.get(f"/v1/tenants/{tenant}/resources/summary", headers=headers)).json()
    [last] = summary["scans"]
    assert last["status"] == "partial"
    assert f"555555555555 assume: {code}" in last["errors"]
    # Every account unanswered: still partial, never "skipped" (no access anywhere).
    throttled.add(account)
    assert await scanner.scan_connection(tid, cid) == "partial"
    assert dict(owner_sql(access, connection)) == {account: True, "555555555555": True}


async def test_no_access_anywhere_is_skipped(client: AsyncClient, login, owner_sql, world) -> None:
    tenant, connection, account, headers = await setup(client, login, owner_sql)
    world.no_access = {account, "555555555555"}
    assert await scanner.scan_connection(uuid.UUID(tenant), uuid.UUID(connection)) == "skipped"
    body = (await client.get(f"/v1/tenants/{tenant}/resources/summary", headers=headers)).json()
    assert body["counts"] == []

    owner_sql("UPDATE cloud_connection SET status = 'failed' WHERE id = %s", connection)
    assert await scanner.scan_connection(uuid.UUID(tenant), uuid.UUID(connection)) == "skipped"


async def test_discovery_queues_the_scan_and_poll_covers_usable_connections(
    client: AsyncClient, login, owner_sql, monkeypatch, world
) -> None:
    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.connectors import jobs as connector_jobs
    from cloudoptics.inventory import jobs

    tenant, connection, _, _ = await setup(client, login, owner_sql)
    queued: list[str] = []

    async def fake_defer(app, tenant_id, connection_id):  # type: ignore[no-untyped-def]
        queued.append(connection_id)

    monkeypatch.setattr(jobs, "defer_scan", fake_defer)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    assert await connector_jobs.discover(tenant, connection) == "skipped"  # standalone
    assert queued == [connection]

    queued.clear()
    count = await jobs.poll(0)
    assert connection in queued and count == len(queued)


async def test_admins_scan_now_and_get_a_resource_quick_create_link(
    client: AsyncClient, login, owner_sql, monkeypatch, world
) -> None:
    from cloudoptics.platform.settings import get_settings

    tenant, connection, account, headers = await setup(client, login, owner_sql)
    base = f"/v1/tenants/{tenant}/connections/{connection}"
    world.no_access = {account, "555555555555"}
    r = await client.post(f"{base}/scan", headers=headers)
    assert r.status_code == 200
    assert r.json() == {
        "status": "skipped",
        "accounts": [
            {"awsAccountId": a, "access": False, "error": "AccessDenied", "rollout": None}
            for a in sorted([account, "555555555555"])
        ],
    }

    world.no_access = {"555555555555"}  # the resource stack is now in the account
    body = (await client.post(f"{base}/scan", headers=headers)).json()
    assert body["status"] == "succeeded"
    assert {a["awsAccountId"]: a["error"] for a in body["accounts"]} == {
        account: None,
        "555555555555": "AccessDenied",
    }
    accounts = (await client.get(f"/v1/tenants/{tenant}/accounts", headers=headers)).json()
    assert accounts["coverage"]["withResourceAccess"] == 1
    assert owner_sql("SELECT count(*) FROM recommendation WHERE tenant_id = %s", tenant)[0][0] > 0

    setup_body = (await client.get(f"{base}/setup", headers=headers)).json()
    assert setup_body["resourceQuickCreateUrl"] is None  # templates not in S3 in tests
    monkeypatch.setattr(get_settings(), "cfn_quick_create_enabled", True)
    url = (await client.get(f"{base}/setup", headers=headers)).json()["resourceQuickCreateUrl"]
    assert "stackName=cloudoptics-resource-access" in url
    assert "resource-role.yaml" in url and "param_CreateCurExport" not in url
    assert f"param_ExternalId={setup_body['externalId']}" in url.replace("%3D", "=")

    # A StackSet for member accounts is offered to management (payer) connections only.
    standalone = (await client.get(f"{base}/setup", headers=headers)).json()
    assert standalone["resourceStacksetQuickCreateUrl"] is None
    owner_sql("UPDATE cloud_connection SET account_type = 'management' WHERE id = %s", connection)
    payer = (await client.get(f"{base}/setup", headers=headers)).json()
    stackset = payer["resourceStacksetQuickCreateUrl"]
    assert "stackName=cloudoptics-resource-stackset" in stackset
    assert "resource-stackset.yaml" in stackset and "param_ResourceTemplateUrl=" in stackset
    assert payer["resourceStacksetDownloadUrl"].endswith("/resource-stackset.yaml")

    owner_sql("UPDATE cloud_connection SET status = 'failed' WHERE id = %s", connection)
    assert (await client.post(f"{base}/scan", headers=headers)).status_code == 409


async def test_queued_scan_shows_access_at_once(
    client: AsyncClient, login, owner_sql, monkeypatch, world
) -> None:
    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.inventory import jobs
    from cloudoptics.platform.settings import get_settings

    tenant, connection, account, headers = await setup(client, login, owner_sql)
    world.no_access = {"555555555555"}
    queued: list[str] = []

    async def fake_defer(app, tenant_id, connection_id):  # type: ignore[no-untyped-def]
        queued.append(connection_id)

    monkeypatch.setattr(jobs, "defer_scan", fake_defer)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    r = await client.post(f"/v1/tenants/{tenant}/connections/{connection}/scan", headers=headers)
    assert r.status_code == 202 and r.json()["status"] == "queued"
    assert queued == [connection]
    accounts = (await client.get(f"/v1/tenants/{tenant}/accounts", headers=headers)).json()
    assert {a["awsAccountId"]: a["resourceAccess"] for a in accounts["accounts"]} == {
        account: True,
        "555555555555": False,
    }


def test_progress_estimates_accounts_not_reached_yet() -> None:
    progress = scanner.ScanProgress(accounts=3, regions_per_account=17)
    assert progress.snapshot() == {"regionsDone": 0, "regionsTotal": 51}
    progress.account_regions(20)
    for _ in range(5):
        progress.region_done()
    # Two accounts to go, counted at the 20 regions seen so far.
    assert progress.snapshot() == {"regionsDone": 5, "regionsTotal": 60}
    progress.account_regions(0)  # no access: nothing to scan there
    assert progress.snapshot() == {"regionsDone": 5, "regionsTotal": 40}


@pytest.mark.timing
async def test_a_running_scan_shows_its_progress_until_it_finishes(
    client: AsyncClient, login, owner_sql, monkeypatch, world
) -> None:
    import time

    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.inventory import jobs
    from cloudoptics.platform.settings import get_settings

    tenant, connection, _, headers = await setup(client, login, owner_sql)
    world.no_access = {"555555555555"}
    summary = f"/v1/tenants/{tenant}/resources/summary"

    async def fake_defer(app, tenant_id, connection_id):  # type: ignore[no-untyped-def]
        pass

    monkeypatch.setattr(jobs, "defer_scan", fake_defer)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    # Scan now: running at once, waiting for the worker.
    r = await client.post(f"/v1/tenants/{tenant}/connections/{connection}/scan", headers=headers)
    assert r.status_code == 202
    [last] = (await client.get(summary, headers=headers)).json()["scans"]
    assert (last["status"], last["progress"], last["finishedAt"]) == ("running", None, None)
    # A second press while it runs adds nothing.
    await client.post(f"/v1/tenants/{tenant}/connections/{connection}/scan", headers=headers)

    # The worker takes the queued scan over and records its progress as it goes.
    monkeypatch.setattr(scanner, "PROGRESS_SECONDS", 0.05)
    seen: list[Any] = []
    real = scanner.scan_account

    def slow(aws: Any, account_id: str, progress: Any = None) -> Any:
        result = real(aws, account_id, progress)
        # Still inside the scan: wait for the progress writer to catch up with the regions.
        deadline = time.monotonic() + 5
        while True:
            row = owner_sql(
                "SELECT status, scope->'progress' FROM sync_run WHERE connection_id = %s",
                connection,
            )
            done = row[0][1] and row[0][1]["regionsDone"] == progress.snapshot()["regionsDone"]
            if done or time.monotonic() > deadline:
                seen.append(row)
                return result
            time.sleep(0.05)

    monkeypatch.setattr(scanner, "scan_account", slow)
    assert await scanner.scan_connection(uuid.UUID(tenant), uuid.UUID(connection)) == "succeeded"
    # The total also counts an account not scanned yet at the average seen so far.
    [[(status, progress)]] = seen
    assert status == "running" and 0 < progress["regionsDone"] <= progress["regionsTotal"]
    runs = owner_sql(
        "SELECT status FROM sync_run WHERE connection_id = %s AND job_type = 'inventory.scan'",
        connection,
    )
    assert runs == [("succeeded",)]
    [last] = (await client.get(summary, headers=headers)).json()["scans"]
    assert last["status"] == "succeeded" and last["progress"] is None
    assert last["regions"] == progress["regionsDone"]  # every region of the account


async def test_a_scan_that_never_finished_stops_showing_as_running(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, _, headers = await setup(client, login, owner_sql)
    world.no_access = {"555555555555"}
    summary = f"/v1/tenants/{tenant}/resources/summary"
    owner_sql(
        "INSERT INTO sync_run (id, tenant_id, connection_id, job_type, status, started_at) "
        "VALUES (gen_random_uuid(), %s, %s, 'inventory.scan', 'running', "
        "now() - interval '1 hour')",
        tenant,
        connection,
    )
    [last] = (await client.get(summary, headers=headers)).json()["scans"]
    assert (last["status"], last["errors"], last["progress"]) == ("failed", ["interrupted"], None)

    # The next scan records it as failed for good.
    await scanner.scan_connection(uuid.UUID(tenant), uuid.UUID(connection))
    assert owner_sql(
        "SELECT status, error_detail FROM sync_run WHERE connection_id = %s "
        "AND job_type = 'inventory.scan' ORDER BY started_at",
        connection,
    ) == [("failed", "interrupted"), ("succeeded", None)]


NAT_GATEWAYS = [
    {
        "NatGatewayId": "nat-routed",
        "State": "available",
        "VpcId": "vpc-1",
        "SubnetId": "subnet-pub",
        "CreateTime": LAUNCH,
        "NatGatewayAddresses": [{"AllocationId": "eipalloc-nat", "PublicIp": "203.0.113.9"}],
        "Tags": [{"Key": "Name", "Value": "egress"}],
    },
    {"NatGatewayId": "nat-unrouted", "State": "available", "VpcId": "vpc-1"},
]
ROUTE_TABLES = [
    {
        "RouteTableId": "rtb-private",
        "VpcId": "vpc-1",
        "Routes": [
            {"DestinationCidrBlock": "10.0.0.0/16", "GatewayId": "local"},
            {"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-routed"},
            {"DestinationIpv6CidrBlock": "64:ff9b::/96", "NatGatewayId": "nat-routed"},
        ],
        "Associations": [{"SubnetId": "subnet-b"}, {"SubnetId": "subnet-a"}],
    },
    {
        "RouteTableId": "rtb-main",
        "VpcId": "vpc-1",
        "Routes": [{"DestinationPrefixListId": "pl-1", "NatGatewayId": "nat-routed"}],
        "Associations": [{"Main": True}],
    },
    {"RouteTableId": "rtb-public", "VpcId": "vpc-1", "Routes": [{"GatewayId": "igw-1"}]},
]


def nat_configs(owner_sql, connection: str) -> dict[str, dict[str, Any]]:  # type: ignore[no-untyped-def]
    return dict(
        owner_sql(
            "SELECT resource_id, config FROM resource WHERE resource_type = 'nat_gateway' "
            "AND region_id = 'eu-west-1' AND connection_id = %s",
            connection,
        )
    )


async def test_scan_records_the_route_tables_that_send_traffic_to_each_nat_gateway(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, _, _ = await setup(client, login, owner_sql)
    world.no_access = {"555555555555"}
    world.nat_gateways, world.route_tables = NAT_GATEWAYS, ROUTE_TABLES

    assert await scanner.scan_connection(uuid.UUID(tenant), uuid.UUID(connection)) == "succeeded"
    configs = nat_configs(owner_sql, connection)
    routed, unrouted = configs["nat-routed"], configs["nat-unrouted"]
    assert routed["routeTablesStatus"] == "checked" and routed["routeTablesCheckedAt"]
    assert routed["routeTables"] == [
        {
            "routeTableId": "rtb-private",
            "vpcId": "vpc-1",
            "destinations": ["0.0.0.0/0", "64:ff9b::/96"],
            "subnetIds": ["subnet-a", "subnet-b"],
            "main": False,
        },
        {
            "routeTableId": "rtb-main",
            "vpcId": "vpc-1",
            "destinations": ["pl-1"],
            "subnetIds": [],
            "main": True,
        },
    ]
    assert (routed["subnetId"], routed["allocationIds"]) == ("subnet-pub", ["eipalloc-nat"])
    assert unrouted["routeTablesStatus"] == "checked" and unrouted["routeTables"] == []
    name = owner_sql(
        "SELECT name, state FROM resource WHERE resource_id = 'nat-routed' "
        "AND region_id = 'eu-west-1' AND connection_id = %s",
        connection,
    )
    assert name == [("egress", "available")]


async def test_route_tables_are_only_read_where_there_are_nat_gateways(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, _, _ = await setup(client, login, owner_sql)
    world.no_access = {"555555555555"}
    world.route_tables = ROUTE_TABLES
    assert await scanner.scan_connection(uuid.UUID(tenant), uuid.UUID(connection)) == "succeeded"
    assert world.route_table_calls == []
    assert nat_configs(owner_sql, connection) == {}


async def test_route_tables_access_denied_keeps_the_scan_going(
    client: AsyncClient, login, owner_sql, world
) -> None:
    """A connection still on template 2.0.3 cannot call DescribeRouteTables."""
    tenant, connection, account, headers = await setup(client, login, owner_sql)
    world.no_access = {"555555555555"}
    world.nat_gateways, world.route_tables_error = NAT_GATEWAYS, "UnauthorizedOperation"

    assert await scanner.scan_connection(uuid.UUID(tenant), uuid.UUID(connection)) == "partial"
    configs = nat_configs(owner_sql, connection)
    assert set(configs) == {"nat-routed", "nat-unrouted"}
    assert all(
        c["routeTablesStatus"] == "access_denied" and c["routeTables"] is None
        for c in configs.values()
    )
    # Every other resource in the region is still there, and the region still counts.
    assert owner_sql(
        "SELECT count(*) FROM resource WHERE connection_id = %s AND region_id = 'eu-west-1' "
        "AND deleted_at IS NULL",
        connection,
    ) == [(11,)]
    summary = (await client.get(f"/v1/tenants/{tenant}/resources/summary", headers=headers)).json()
    [last] = summary["scans"]
    assert last["status"] == "partial" and last["regions"] == 2
    assert sorted(last["errors"]) == [
        f"{account} {region}: route tables UnauthorizedOperation (update CloudOptics access)"
        for region in ("af-south-1", "eu-west-1")
    ]

    # Another error says so without asking for an update.
    world.route_tables_error = "RequestLimitExceeded"
    assert await scanner.scan_connection(uuid.UUID(tenant), uuid.UUID(connection)) == "partial"
    assert {c["routeTablesStatus"] for c in nat_configs(owner_sql, connection).values()} == {
        "error"
    }

    # After the update to 2.0.4 the next scan checks them.
    world.route_tables_error, world.route_tables = None, ROUTE_TABLES
    assert await scanner.scan_connection(uuid.UUID(tenant), uuid.UUID(connection)) == "succeeded"
    assert nat_configs(owner_sql, connection)["nat-routed"]["routeTablesStatus"] == "checked"


async def test_bill_only_accounts_are_capped_and_account_ids_are_checked(
    client: AsyncClient, login, owner_sql, world, monkeypatch
) -> None:
    """Accounts known only from the customer's bills (no org_status) are scanned up to a cap,
    the connection's own account first; every account the Organization lists is scanned
    (audit run 1, lead 14)."""
    import psycopg

    from cloudoptics.platform.settings import get_settings

    tenant, connection, account, _ = await setup(client, login, owner_sql)
    bill_only = [f"5555555555{i:02d}" for i in range(6)]  # 555555555555 is in setup
    listed = ["700000000001", "700000000002"]
    for acct in bill_only:
        owner_sql(
            "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
            "account_type) VALUES (gen_random_uuid(), %s, %s, %s, 'member')",
            tenant,
            connection,
            acct,
        )
    for acct, status in [*((a, "ACTIVE") for a in listed), ("700000000003", "SUSPENDED")]:
        owner_sql(
            "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
            "account_type, org_status) VALUES (gen_random_uuid(), %s, %s, %s, 'member', %s)",
            tenant,
            connection,
            acct,
            status,
        )
    monkeypatch.setattr(get_settings(), "max_bill_only_accounts", 3)
    await scanner.scan_connection(uuid.UUID(tenant), uuid.UUID(connection))
    scanned = sorted({arn.split(":")[4] for arn in world.assumed})
    assert scanned == sorted([account, "555555555500", "555555555501", *listed])

    # The column takes 12 digits only, as cloud_connection's does.
    for bad in ("12345", "abcdefghijkl"):
        with pytest.raises(psycopg.errors.CheckViolation):
            owner_sql(
                "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
                "account_type) VALUES (gen_random_uuid(), %s, %s, %s, 'member')",
                tenant,
                connection,
                bad,
            )
