"""Discovery: assume the map role per account, run the collectors, store an immutable snapshot.

The AWS side is real boto3 clients answering from canned responses (documented shapes from
tests/fixtures/aws_map), with the allow-list guard of ``costmap_stub``: any call outside the map
role's actions fails the test. The database side is the real schema under row-level security.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from botocore.awsrequest import AWSResponse
from costmap_stub import load, stubbed
from fake_aws import client_error
from httpx import AsyncClient
from sqlalchemy import text
from test_ingestion import connected

from cloudoptics.connectors import aws
from cloudoptics.connectors import service as connectors

MEMBER = "555555555555"
FIXTURE_ACCOUNT = "111122223333"
US = "us-east-1"
EU = "eu-west-1"
Answer = dict[str, Any] | str  # a response, or an AWS error code


def discovery() -> Any:
    from cloudoptics.costmap import discovery as module

    return module


def fixture_for(name: str, acct: str) -> dict[str, Any]:
    """A documented response with the fixture's account replaced by the test's own."""
    data: dict[str, Any] = json.loads(json.dumps(load(name)).replace(FIXTURE_ACCOUNT, acct))
    return data


class World:
    """What each account's AWS answers. ``answers[(service, operation)]`` is a response, an
    error code, or a function of (region, params); anything not listed answers ``{}``."""

    def __init__(self, enabled: tuple[str, ...] = (US, EU)) -> None:
        self.enabled = enabled
        self.answers: dict[tuple[str, str], Answer | Callable[..., Answer]] = {}
        self.assume_errors: dict[str, Exception] = {}
        self.assumed: list[tuple[str, str]] = []
        self.calls: list[tuple[str, str, str, dict[str, Any]]] = []
        self.built: list[tuple[str, str, int]] = []
        self.lock = threading.Lock()

    def answer(self, service: str, op: str, region: str, params: dict[str, Any]) -> Answer:
        if (service, op) == ("ec2", "DescribeRegions"):
            return {"Regions": [{"RegionName": r} for r in self.enabled]}
        found = self.answers.get((service, op), {})
        return found(region, params) if callable(found) else found


def canned(world: World, service: str, region: str) -> Any:
    client, _ = stubbed(service, region)  # the allow-list guard comes with it

    def remember(params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
        context["api_params"] = dict(params)

    def respond(model: Any, context: dict[str, Any], **_: Any) -> Any:
        api_params = context.get("api_params", {})
        with world.lock:
            world.calls.append((service, region, model.name, api_params))
        found = world.answer(service, model.name, region, api_params)
        if isinstance(found, str):
            error = {"Error": {"Code": found, "Message": found}, "ResponseMetadata": {}}
            return AWSResponse(None, 400, {}, None), error
        return AWSResponse(None, 200, {}, None), dict(found)

    client.meta.events.register("before-parameter-build.*.*", remember)
    client.meta.events.register("before-call.*.*", respond)
    return client


class MapSession:
    def __init__(self, world: World) -> None:
        self.world = world

    def client(self, service: str, region: str = US) -> Any:
        with self.world.lock:
            self.world.built.append((service, region, threading.get_ident()))
        return canned(self.world, service, region)


class MapFactory:
    def __init__(self, world: World) -> None:
        self.world = world

    def assume(self, role_arn: str, external_id: str, name: str) -> MapSession:
        account = role_arn.split(":")[4]
        assert role_arn == aws.map_role_arn(account)
        assert name.endswith("-map")
        self.world.assumed.append((account, name))
        if account in self.world.assume_errors:
            raise self.world.assume_errors[account]
        return MapSession(self.world)


@pytest.fixture
def world():  # type: ignore[no-untyped-def]
    w = World()
    connectors.set_session_factory(MapFactory(w))
    yield w
    connectors.set_session_factory(None)


async def mapped(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, *, member: bool = False
) -> tuple[uuid.UUID, uuid.UUID, str]:
    """A healthy AWS connection with the map on, and its accounts."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    [(acct,)] = owner_sql(
        "SELECT provider_account_id FROM cloud_connection WHERE id = %s", connection
    )
    owner_sql("UPDATE cloud_connection SET map_access = 'on' WHERE id = %s", connection)
    accounts = [(str(acct), "standalone")] + ([(MEMBER, "member")] if member else [])
    for a, kind in accounts:
        owner_sql(
            "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
            "account_type) VALUES (gen_random_uuid(), %s, %s, %s, %s)",
            tenant,
            connection,
            a,
            kind,
        )
    return uuid.UUID(tenant), uuid.UUID(connection), str(acct)


def snapshots(owner_sql, connection: uuid.UUID) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT id, status, node_count, collector_version, regions, coverage, finished_at "
        "FROM map_snapshot WHERE connection_id = %s ORDER BY started_at DESC, id DESC",
        str(connection),
    )


def costed(
    owner_sql, tenant: uuid.UUID, connection: uuid.UUID, region: str | None, days: int
) -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO cost_daily (tenant_id, connection_id, usage_date, billing_period, "
        "provider_account_id, service_code, service_name, service_category, region_id, "
        "charge_category, "
        "billed_cost_usd, effective_cost_usd, net_cost_usd, data_version) VALUES (%s, %s, "
        "current_date - %s, date_trunc('month', current_date - %s)::date, '111122223333', "
        "'AmazonEC2', 'EC2', 'Compute', %s, 'Usage', 1, 1, 1, 'v1')",
        str(tenant),
        str(connection),
        days,
        days,
        region,
    )


def tagged_world(world: World, acct: str) -> str:
    """A VPC, a bucket and a stack; the tagging API tags the VPC, and the stack holds both."""
    vpc = "vpc-0ee975135dEXAMPLE"
    vpc_arn = f"arn:aws:ec2:{US}:{acct}:vpc/{vpc}"
    world.answers[("ec2", "DescribeVpcs")] = lambda region, _: (
        fixture_for("ec2_describe_vpcs", acct) if region == US else {}
    )
    world.answers[("s3", "ListBuckets")] = fixture_for("s3_list_buckets", acct)
    world.answers[("s3", "GetBucketTagging")] = load("s3_get_bucket_tagging")
    world.answers[("cloudformation", "ListStacks")] = lambda region, _: (
        fixture_for("cloudformation_list_stacks", acct) if region == US else {}
    )
    resources = fixture_for("cloudformation_list_stack_resources", acct)
    resources["StackResourceSummaries"].append(
        {
            "LogicalResourceId": "Vpc",
            "PhysicalResourceId": vpc,
            "ResourceType": "AWS::EC2::VPC",
            "LastUpdatedTimestamp": "2026-03-01T10:00:00Z",
            "ResourceStatus": "CREATE_COMPLETE",
        }
    )
    world.answers[("cloudformation", "ListStackResources")] = lambda region, params: (
        resources if "orders-api/" in str(params.get("StackName")) else {}
    )
    tags = fixture_for("tagging_get_resources", acct)
    tags["ResourceTagMappingList"].append(
        {
            "ResourceARN": vpc_arn,
            "Tags": [{"Key": "Name", "Value": "from-tagging"}, {"Key": "team", "Value": "orders"}],
        }
    )
    world.answers[("resourcegroupstaggingapi", "GetResources")] = lambda region, _: (
        tags if region == US else {}
    )
    return vpc


# Snapshots ----------------------------------------------------------------------------------


async def test_discovery_writes_snapshot_and_nodes(
    client: AsyncClient, login, owner_sql, world
) -> None:
    from cloudoptics.platform.db import get_sessionmaker, scope

    tenant, connection, acct = await mapped(client, login, owner_sql)
    tagged_world(world, acct)
    assert await discovery().discover_connection(tenant, connection) == "succeeded"
    [(snap, status, count, version, regions, coverage, finished)] = snapshots(owner_sql, connection)
    assert (status, version, regions) == ("succeeded", "s3.0", [US])
    assert finished is not None
    nodes = owner_sql(
        "SELECT tenant_id, kind, native_id, account_id, region FROM map_node "
        "WHERE snapshot_id = %s",
        snap,
    )
    assert count == len(nodes) > 0
    assert {str(n[0]) for n in nodes} == {str(tenant)}
    assert {n[3] for n in nodes} == {acct}
    kinds = {(n[1], n[2]) for n in nodes}
    assert ("vpc", "vpc-0ee975135dEXAMPLE") in kinds
    assert ("s3_bucket", "orders-assets") in kinds
    assert coverage["accounts"] == {acct: "ok"}
    assert coverage["calls"]["ec2:DescribeVpcs"] == {US: "ok"}
    assert coverage["calls"]["ec2:DescribeRegions"] == {US: "ok"}
    assert "uncovered" in coverage
    assert world.assumed == [(acct, aws.session_name(tenant, "map"))]

    # Row-level security: another workspace sees neither the snapshot nor its nodes.
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.uuid4())
        seen = await session.execute(text("SELECT count(*) FROM map_snapshot"))
        assert seen.scalar() == 0
        seen = await session.execute(text("SELECT count(*) FROM map_node"))
        assert seen.scalar() == 0


async def test_tags_merged_by_arn_and_stack_set(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, acct = await mapped(client, login, owner_sql)
    vpc = tagged_world(world, acct)
    assert await discovery().discover_connection(tenant, connection) == "succeeded"
    [snap] = [s[0] for s in snapshots(owner_sql, connection)]
    rows = {
        r[0]: r[1:]
        for r in owner_sql(
            "SELECT native_id, tags, cfn_stack, attrs FROM map_node WHERE snapshot_id = %s",
            snap,
        )
    }
    tags, stack, attrs = rows[vpc]
    # The collector's own Name wins; the tag only the tagging API knows is added.
    assert tags == {"Name": "MyVPC", "team": "orders"}
    assert stack == "orders-api"
    assert "team" not in attrs and "Tags" not in attrs
    # A bucket's stack is found by (Region, bucket name), as ListStackResources gives it.
    assert rows["orders-assets"][1] == "orders-api"
    assert rows["orders-assets"][0] == {"app": "orders", "env": "prod"}


async def test_bucket_tags_use_a_client_per_region(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, acct = await mapped(client, login, owner_sql)
    tagged_world(world, acct)
    costed(owner_sql, tenant, connection, EU, 3)
    assert await discovery().discover_connection(tenant, connection) == "succeeded"
    tagging = {
        (region, params.get("Bucket"))
        for _, region, op, params in world.calls
        if op == "GetBucketTagging"
    }
    # The eu-west-1 bucket is read through an eu-west-1 client: s3_by_region was supplied.
    assert tagging == {(US, "orders-assets"), (EU, "orders-logs-eu")}
    assert {("s3", US), ("s3", EU)} <= {(s, r) for s, r, _ in world.built}


async def test_clients_are_built_in_the_calling_thread(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    costed(owner_sql, tenant, connection, EU, 1)
    assert await discovery().discover_connection(tenant, connection) == "succeeded"
    assert len({thread for _, _, thread in world.built}) == 1
    regional = {(s, r) for s, r, _ in world.built if s == "rds"}
    assert regional == {("rds", US), ("rds", EU)}
    # A second run assumes the role again and builds new clients: nothing is cached.
    before = len(world.built)
    assert await discovery().discover_connection(tenant, connection) == "succeeded"
    assert len(world.assumed) == 2
    assert len(world.built) == 2 * before


async def test_empty_region_succeeds(client: AsyncClient, login, owner_sql, world) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    assert await discovery().discover_connection(tenant, connection) == "succeeded"
    [(_, status, count, *_)] = snapshots(owner_sql, connection)
    assert (status, count) == ("succeeded", 0)


async def test_denied_call_makes_snapshot_partial(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    world.answers[("rds", "DescribeDBInstances")] = "AccessDenied"
    assert await discovery().discover_connection(tenant, connection) == "partial"
    [(_, status, _, _, _, coverage, _)] = snapshots(owner_sql, connection)
    assert status == "partial"
    assert coverage["calls"]["rds:DescribeDBInstances"] == {US: "denied"}


# Skips ----------------------------------------------------------------------------------------


async def test_skips_when_map_not_on(client: AsyncClient, login, owner_sql, world) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    for value in ("off", "requested", "lost"):
        owner_sql("UPDATE cloud_connection SET map_access = %s WHERE id = %s", value, connection)
        assert await discovery().discover_connection(tenant, connection) == "skipped"
    assert snapshots(owner_sql, connection) == []
    assert world.assumed == []


async def test_skips_non_aws_connections(client: AsyncClient, login, owner_sql, world) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET provider = 'gcp' WHERE id = %s", connection)
    assert await discovery().discover_connection(tenant, connection) == "skipped"
    assert snapshots(owner_sql, connection) == []
    assert world.assumed == []


async def test_skips_unusable_and_disconnected_connections(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    for status in ("failed", "disconnected"):
        owner_sql("UPDATE cloud_connection SET status = %s WHERE id = %s", status, connection)
        assert await discovery().discover_connection(tenant, connection) == "skipped"
    assert snapshots(owner_sql, connection) == []
    assert world.assumed == []


# Map role access --------------------------------------------------------------------------


async def test_discovery_marks_map_lost_when_role_disappears(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, acct = await mapped(client, login, owner_sql)
    world.assume_errors[acct] = client_error("AccessDenied", "AssumeRole")
    state = "SELECT map_access, status, health, last_error FROM cloud_connection WHERE id = %s"
    [(_, *billing)] = owner_sql(state, str(connection))
    assert await discovery().discover_connection(tenant, connection) == "failed"
    [(access, *after)] = owner_sql(state, str(connection))
    assert access == "lost"
    assert after == billing  # the map role is optional: billing health is untouched (S4)
    [(_, snap_status, _, _, _, coverage, _)] = snapshots(owner_sql, connection)
    assert snap_status == "failed"
    assert coverage["accounts"] == {acct: "no_map_role"}
    audit = owner_sql(
        "SELECT before, after FROM audit_log WHERE tenant_id = %s "
        "AND action = 'connection.map_lost'",
        str(tenant),
    )
    assert audit == [({"mapAccess": "on"}, {"mapAccess": "lost"})]


@pytest.mark.parametrize(
    "error", ["Throttling", "InternalFailure", "timeout", "InvalidClientTokenId", "renewal"]
)
async def test_transient_assume_error_keeps_map_on(
    client: AsyncClient, login, owner_sql, world, error: str
) -> None:
    """``renewal``: the broker's renewal refused, AWS's AccessDenied about us, never the map
    role gone (#221 review)."""
    from botocore.exceptions import ConnectTimeoutError

    tenant, connection, acct = await mapped(client, login, owner_sql)
    world.assume_errors[acct] = (
        ConnectTimeoutError(endpoint_url="https://sts.amazonaws.com")
        if error == "timeout"
        else aws.BrokerRenewalError(client_error("AccessDenied").response, "AssumeRole")
        if error == "renewal"
        else client_error(error, "AssumeRole")
    )
    assert await discovery().discover_connection(tenant, connection) == "failed"
    [(access,)] = owner_sql(
        "SELECT map_access FROM cloud_connection WHERE id = %s", str(connection)
    )
    assert access == "on"
    [(_, _, _, _, _, coverage, _)] = snapshots(owner_sql, connection)
    assert coverage["accounts"] == {acct: "error"}


async def test_member_account_without_role_is_partial(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, acct = await mapped(client, login, owner_sql, member=True)
    world.assume_errors[MEMBER] = client_error("AccessDenied", "AssumeRole")
    assert await discovery().discover_connection(tenant, connection) == "partial"
    [(_, status, _, _, _, coverage, _)] = snapshots(owner_sql, connection)
    assert status == "partial"
    assert coverage["accounts"] == {acct: "ok", MEMBER: "no_map_role"}
    [(access,)] = owner_sql(
        "SELECT map_access FROM cloud_connection WHERE id = %s", str(connection)
    )
    assert access == "on"  # only the connection's own account can lose the map


# Regions and time ---------------------------------------------------------------------------


async def test_regions_limited_to_costed_plus_us_east_1(
    client: AsyncClient, login, owner_sql, world
) -> None:
    from cloudoptics.platform.db import get_sessionmaker, scope

    tenant, connection, _ = await mapped(client, login, owner_sql)
    costed(owner_sql, tenant, connection, EU, 2)
    costed(owner_sql, tenant, connection, "ap-south-1", 40)  # too old
    costed(owner_sql, tenant, connection, "af-south-1", 1)  # not enabled
    costed(owner_sql, tenant, connection, None, 1)  # global charges
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        scan = await discovery().regions_to_scan(
            session, connection, ["us-east-1", "eu-west-1", "ap-south-1", "eu-north-1"]
        )
        assert scan == [EU, US]
        assert await discovery().regions_to_scan(session, connection, [EU]) == [EU]
    assert await discovery().discover_connection(tenant, connection) == "succeeded"
    [(_, _, _, _, regions, _, _)] = snapshots(owner_sql, connection)
    assert regions == [EU, US]
    scanned = {r for s, r, op, _ in world.calls if op == "DescribeVpcs"}
    assert scanned == {EU, US}


def costed_on(owner_sql, tenant: uuid.UUID, connection: uuid.UUID, region: str, day: date) -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO cost_daily (tenant_id, connection_id, usage_date, billing_period, "
        "provider_account_id, service_code, service_name, service_category, region_id, "
        "charge_category, billed_cost_usd, effective_cost_usd, net_cost_usd, data_version) "
        "VALUES (%s, %s, %s, date_trunc('month', CAST(%s AS date))::date, '111122223333', "
        "'AmazonEC2', 'EC2', 'Compute', %s, 'Usage', 1, 1, 1, 'v1')",
        str(tenant),
        str(connection),
        day,
        day,
        region,
    )


SESSION_ZONE = text("SELECT set_config('TimeZone', :zone, true)")
SESSION_NOW = text("SELECT now()")


async def test_costed_regions_count_utc_days_whatever_the_session_zone(
    client: AsyncClient, login, owner_sql, world
) -> None:
    """``cost_daily.usage_date`` is a UTC day (the bill's ``ChargePeriodStart`` in UTC,
    ``ingestion/focus.py``), so the 35 days count back from today in UTC, not from the database
    session's date. At any hour one of these zones is on another date than UTC: 14 hours ahead
    from 10:00 UTC, 12 behind before 12:00. There, ``current_date`` moved the edge by a day."""
    from cloudoptics.platform.db import get_sessionmaker, scope

    tenant, connection, _ = await mapped(client, login, owner_sql)
    now = datetime.now(UTC)
    zone, hours = ("Pacific/Kiritimati", 14) if now.hour >= 10 else ("Etc/GMT+12", -12)
    edge = now.date() - timedelta(days=discovery().COST_DAYS)
    costed_on(owner_sql, tenant, connection, EU, edge)  # 35 UTC days back: counted
    costed_on(owner_sql, tenant, connection, "ap-south-1", edge - timedelta(days=1))  # 36: not
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        await session.execute(SESSION_ZONE, {"zone": zone})
        raw = (await session.execute(SESSION_NOW)).scalar_one()
        # The session's zone reached Python (psycopg 3.3's ``_tz.get_tzinfo`` logs "unknown
        # PostgreSQL timezone" and uses UTC for a zone it cannot map), and its date is not UTC's:
        # otherwise this test would test nothing.
        assert raw.utcoffset() == timedelta(hours=hours)
        assert raw.date() != raw.astimezone(UTC).date()
        scan = await discovery().regions_to_scan(session, connection, [US, EU, "ap-south-1"])
    assert scan == [EU, US]


async def test_deadline_marks_unstarted_regions_error(
    client: AsyncClient, login, owner_sql, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    monkeypatch.setattr(discovery(), "DISCOVERY_DEADLINE_S", 0)
    assert await discovery().discover_connection(tenant, connection) == "partial"
    [(_, status, count, _, _, coverage, _)] = snapshots(owner_sql, connection)
    assert (status, count) == ("partial", 0)
    assert coverage["calls"]["ec2:DescribeVpcs"] == {US: "error"}
    assert not any(op == "DescribeVpcs" for *_, op, _ in world.calls)


async def test_stale_running_snapshot_is_marked_failed(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    insert = (
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, started_at, status, "
        "collector_version) VALUES (%s, %s, %s, now() - make_interval(secs => %s), 'running', "
        "'s1.0')"
    )
    stale, fresh = uuid.uuid4(), uuid.uuid4()
    owner_sql(insert, str(stale), str(tenant), str(connection), 3600)
    owner_sql(insert, str(fresh), str(tenant), str(connection), 10)
    # Even a run that is skipped tidies up first.
    owner_sql("UPDATE cloud_connection SET map_access = 'requested' WHERE id = %s", str(connection))
    assert await discovery().discover_connection(tenant, connection) == "skipped"
    rows = dict(
        (str(r[0]), (r[1], r[2]))
        for r in owner_sql(
            "SELECT id, status, coverage FROM map_snapshot WHERE connection_id = %s",
            str(connection),
        )
    )
    assert rows[str(stale)][0] == "failed"
    assert rows[str(stale)][1].get("note") == "interrupted"
    assert rows[str(fresh)][0] == "running"


async def test_a_run_already_marked_failed_writes_no_nodes(
    client: AsyncClient, login, owner_sql, world
) -> None:
    from cloudoptics.costmap import snapshots as snapshot_store
    from cloudoptics.costmap.model import MapNodeRecord

    tenant, connection, _ = await mapped(client, login, owner_sql)
    snap = uuid.uuid4()
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, coverage, "
        "collector_version) VALUES (%s, %s, %s, 'failed', '{\"note\": \"interrupted\"}', 's1.0')",
        str(snap),
        str(tenant),
        str(connection),
    )
    node = MapNodeRecord(node_id="vpc-1", kind="vpc", native_id="vpc-1", account_id="111122223333")
    await snapshot_store.finish(
        tenant, connection, snap, nodes=[node], status="succeeded", regions=[], coverage={}
    )
    assert owner_sql("SELECT count(*) FROM map_node WHERE snapshot_id = %s", str(snap)) == [(0,)]
    [(status, coverage)] = owner_sql(
        "SELECT status, coverage FROM map_snapshot WHERE id = %s", str(snap)
    )
    assert (status, coverage) == ("failed", {"note": "interrupted"})


# Retention ----------------------------------------------------------------------------------


def old_snapshot(
    owner_sql, tenant: uuid.UUID, connection: uuid.UUID, status: str, hours: int
) -> str:  # type: ignore[no-untyped-def]
    snap = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, started_at, finished_at, status, "
        "collector_version) VALUES (%s, %s, %s, now() - make_interval(hours => %s), "
        "now() - make_interval(hours => %s), %s, 's1.0')",
        snap,
        str(tenant),
        str(connection),
        hours,
        hours,
        status,
    )
    owner_sql(
        "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, native_id, account_id) "
        "VALUES (%s, %s, 'n', 'vpc', 'vpc-1', '111122223333')",
        str(tenant),
        snap,
    )
    return snap


async def test_retention_keeps_three(client: AsyncClient, login, owner_sql, world) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    old = [old_snapshot(owner_sql, tenant, connection, "succeeded", h) for h in (96, 72, 48, 24)]
    assert await discovery().discover_connection(tenant, connection) == "succeeded"
    kept = [str(s[0]) for s in snapshots(owner_sql, connection)]
    assert len(kept) == 3
    assert kept[1:] == [old[3], old[2]]
    # Their nodes went with them.
    gone = owner_sql("SELECT count(*) FROM map_node WHERE snapshot_id = ANY(%s::uuid[])", old[:2])
    assert gone == [(0,)]


async def test_retention_keeps_last_good_snapshot(
    client: AsyncClient, login, owner_sql, world
) -> None:
    tenant, connection, acct = await mapped(client, login, owner_sql)
    good = old_snapshot(owner_sql, tenant, connection, "partial", 96)
    for hours in (72, 48, 24):
        old_snapshot(owner_sql, tenant, connection, "failed", hours)
    world.assume_errors[acct] = client_error("Throttling", "AssumeRole")
    assert await discovery().discover_connection(tenant, connection) == "failed"
    rows = snapshots(owner_sql, connection)
    statuses = [r[1] for r in rows]
    assert statuses == ["failed", "failed", "failed", "partial"]
    assert str(rows[-1][0]) == good


# Jobs ---------------------------------------------------------------------------------------


async def test_poll_defers_only_map_on_connections(
    client: AsyncClient, login, owner_sql, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.costmap import jobs

    on = await mapped(client, login, owner_sql)
    requested = await mapped(client, login, owner_sql)
    owner_sql(
        "UPDATE cloud_connection SET map_access = 'requested' WHERE id = %s", str(requested[1])
    )
    gone = await mapped(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET status = 'disconnected' WHERE id = %s", str(gone[1]))
    other = await mapped(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET provider = 'gcp' WHERE id = %s", str(other[1]))
    queued: list[tuple[str, str]] = []

    async def fake_defer(app: Any, tenant_id: str, connection_id: str) -> None:
        queued.append((tenant_id, connection_id))

    monkeypatch.setattr(jobs, "defer_discover", fake_defer)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    assert await jobs.poll(0) == len(queued)
    assert (str(on[0]), str(on[1])) in queued
    for skipped in (requested, gone, other):
        assert (str(skipped[0]), str(skipped[1])) not in queued


def registered(name: str) -> Any:
    """The task the cached job app registered as ``name``.

    Tests that clear ``get_job_app``'s cache rebuild the app, and every rebuild namespaces the
    blueprint tasks again (``costmap:costmap:costmap.discover``); production builds it once.
    """
    from cloudoptics.platform.jobs import get_job_app

    [task] = [t for n, t in get_job_app().tasks.items() if n.endswith(name)]
    return task


def test_tasks_registered(app) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.costmap import jobs
    from cloudoptics.platform.jobs import get_job_app

    assert jobs.DISCOVER_TASK == "costmap:costmap.discover"
    discover, poll = registered(jobs.DISCOVER_TASK), registered("costmap:costmap.poll")
    assert discover.queue == "costmap"
    assert discover.retry_strategy is not None
    assert poll.queue == "costmap"
    assert poll.queueing_lock == "costmap.poll"
    crons = {p.task.name: p.cron for p in get_job_app().periodic_registry.periodic_tasks.values()}
    assert crons[poll.name] == "23 3 * * *"


@pytest.fixture
def discover_name(app, monkeypatch: pytest.MonkeyPatch) -> str:  # type: ignore[no-untyped-def]
    """Defer under the name the cached app registered (see ``registered``)."""
    from cloudoptics.costmap import jobs

    name: str = registered(jobs.DISCOVER_TASK).name
    monkeypatch.setattr(jobs, "DISCOVER_TASK", name)
    return name


async def test_defer_discover_lands_on_costmap_queue(app, owner_sql, discover_name) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.costmap.jobs import defer_discover
    from cloudoptics.platform.jobs import get_job_app

    tenant, connection = str(uuid.uuid4()), str(uuid.uuid4())
    await defer_discover(get_job_app(), tenant, connection)
    await defer_discover(get_job_app(), tenant, connection)  # queued once
    rows = owner_sql(
        "SELECT queue_name, task_name, queueing_lock, lock FROM procrastinate_jobs "
        "WHERE args->>'connection_id' = %s",
        connection,
    )
    assert rows == [("costmap", discover_name, f"costmap:{connection}", f"costmap:{connection}")]
    owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", connection)


async def test_inline_mode_runs_discovery_directly(
    client: AsyncClient, login, owner_sql, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cloudoptics.costmap.jobs import start_discover
    from cloudoptics.platform.settings import get_settings

    tenant, connection, _ = await mapped(client, login, owner_sql)
    monkeypatch.setattr(get_settings(), "jobs_mode", "inline")
    assert await start_discover(tenant, connection) == "succeeded"
    assert len(snapshots(owner_sql, connection)) == 1
    jobs = "SELECT count(*) FROM procrastinate_jobs WHERE args->>'connection_id' = %s"
    assert owner_sql(jobs, str(connection)) == [(0,)]


async def test_queue_mode_defers_discovery(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, world, monkeypatch: pytest.MonkeyPatch, discover_name
) -> None:
    from cloudoptics.costmap.jobs import start_discover
    from cloudoptics.platform.settings import get_settings

    tenant, connection, _ = await mapped(client, login, owner_sql)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    assert await start_discover(tenant, connection) == "queued"
    assert snapshots(owner_sql, connection) == []
    jobs = "SELECT queue_name FROM procrastinate_jobs WHERE args->>'connection_id' = %s"
    assert owner_sql(jobs, str(connection)) == [("costmap",)]
    owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", str(connection))


async def test_turning_the_map_on_inline_creates_a_snapshot(
    client: AsyncClient, login, quick_create, owner_sql
) -> None:
    """The real path: the stack's callback validates inline, the map role works, and once
    that transaction commits the first discovery runs."""
    from fake_aws import FakeSession, healthy_clients
    from test_access_connect import account
    from test_costmap_access import connect

    from cloudoptics.costmap.jobs import settle

    acct = account()
    world = World(enabled=(US,))

    class Factory(MapFactory):
        def assume(self, role_arn: str, external_id: str, name: str) -> Any:
            if role_arn.endswith(f"/{aws.MAP_ROLE_NAME}"):
                return super().assume(role_arn, external_id, name)
            return FakeSession(healthy_clients(acct))

    connectors.set_session_factory(Factory(world))
    try:
        tenant, _, _, conn = await connect(client, login, acct, mapEnabled=True)
        await settle()
    finally:
        connectors.set_session_factory(None)
    [(access,)] = owner_sql("SELECT map_access FROM cloud_connection WHERE id = %s", conn)
    assert access == "on"
    [(_, status, _, version, regions, coverage, _)] = snapshots(owner_sql, uuid.UUID(conn))
    assert (status, version, regions) == ("succeeded", "s3.0", [US])
    assert coverage["accounts"] == {acct: "ok"}
    # The check's assume, then the discovery's.
    assert [a for a, _ in world.assumed] == [acct, acct]
    assert str(tenant)
