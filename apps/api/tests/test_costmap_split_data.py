"""AWS split cost allocation data, the founder's Q5 opt-in (cost map stage 3 Task 7).

The template half parses ``infra/cloudformation/cloudoptics-access.yaml``: template 2.2.0 adds
one optional parameter that switches the stack's own CUR 2.0 export to include split cost
allocation data (``INCLUDE_SPLIT_COST_ALLOCATION_DATA``) and the four split columns, and changes
no IAM statement (compared with the 2.1.0 template, ``tests/fixtures/cfn``, from 882939b).

The check half reads the export definition with the customer's existing billing role
(``bcm-data-exports:GetExport``; response shape from the Data Exports API reference, GetExport:
``Export.DataQuery.TableConfigurations.COST_AND_USAGE_REPORT.INCLUDE_SPLIT_COST_ALLOCATION_DATA``,
read 16 Dec 2026) through real boto3 clients with a Stubber and the ``role="billing"`` guard.
"""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from costmap_stub import stubbed
from fake_aws import client_error
from httpx import AsyncClient
from test_cloudformation import TEMPLATES, CfnLoader, load
from test_costmap_discovery import mapped

from cloudoptics.connectors import aws
from cloudoptics.connectors import service as connectors
from cloudoptics.costmap import split_data
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import Settings, get_settings

OLD = Path(__file__).parent / "fixtures" / "cfn" / "cloudoptics-access-2.1.0.yaml"
SITE = TEMPLATES.parents[1] / "apps" / "site" / "public" / "cfn" / "cloudoptics-access.yaml"
SPLIT_COLUMNS = (
    "split_line_item_parent_resource_id",
    "split_line_item_split_cost",
    "split_line_item_unused_cost",
    "split_line_item_split_usage",
)
EXPORT_ARN = "arn:aws:bcm-data-exports:us-east-1:111122223333:export/cloudoptics-cur2-1a2b3c"


def old() -> dict[str, Any]:
    return yaml.load(OLD.read_text(), Loader=CfnLoader)  # noqa: S506


# Template 2.2.0 -------------------------------------------------------------------------------


def test_template_version_220_everywhere() -> None:
    # 2.3.0 (ADR-024 scaling reads on the map role) and 2.4.0 (the guardrail check's budget
    # action read, ADR-026) include 2.2.0's split cost data switch.
    template = load("cloudoptics-access.yaml")
    assert template["Metadata"]["cloudoptics"]["templateVersion"] == "2.4.0"
    assert template["Resources"]["Setup"]["Properties"]["TemplateVersion"] == "2.4.0"
    assert template["Outputs"]["TemplateVersion"]["Value"] == "2.4.0"
    assert aws.ACCESS_TEMPLATE_VERSION == "2.4.0"
    assert aws.SPLIT_TEMPLATE_VERSION == "2.2.0"
    if SITE.exists():  # generated for the site build and git-ignored
        # The site serves the published copy (review I3 of #164); which version that is, and
        # that the app never offers a newer one, is test_access_template_published's job.
        published = TEMPLATES / "published" / "cloudoptics-access.yaml"
        assert SITE.read_bytes() == published.read_bytes()


def test_split_parameter_default_false() -> None:
    template = load("cloudoptics-access.yaml")
    param = template["Parameters"]["IncludeSplitCostAllocationData"]
    assert param["Default"] == "false" and param["AllowedValues"] == ["true", "false"]
    assert "Optional." in param["Description"]
    groups = template["Metadata"]["AWS::CloudFormation::Interface"]["ParameterGroups"]
    [optional] = [g for g in groups if g["Label"]["default"] == "Application map (optional)"]
    assert "IncludeSplitCostAllocationData" in optional["Parameters"]
    assert template["Conditions"]["SplitData"] == {
        "Equals": [{"Ref": "IncludeSplitCostAllocationData"}, "true"]
    }


def export(template: dict[str, Any]) -> dict[str, Any]:
    return template["Resources"]["CurExport"]["Properties"]["Export"]  # type: ignore[no-any-return]


def columns(query: str) -> list[str]:
    selected = query.split("SELECT", 1)[1].split(" FROM ", 1)[0]
    return [c.strip() for c in selected.split(",")]


def resolve(value: Any, split: bool) -> Any:
    """The value CloudFormation would use, with SplitData true or false (!If and !Join only)."""
    if isinstance(value, dict) and set(value) == {"If"}:
        cond, yes, no = value["If"]
        assert cond == "SplitData"
        return resolve(yes if split else no, split)
    if isinstance(value, dict) and set(value) == {"Join"}:
        sep, parts = value["Join"]
        return sep.join(resolve(p, split) for p in parts)
    return value


def test_export_query_and_config_follow_parameter() -> None:
    query = export(load("cloudoptics-access.yaml"))["DataQuery"]
    statement = query["QueryStatement"]
    # One SELECT, the split columns added by !If inside a !Join (review of #148: no copy).
    assert set(statement) == {"Join"}
    assert sum("SELECT" in str(p) for p in statement["Join"][1]) == 1
    with_split, without = resolve(statement, True), resolve(statement, False)
    old_query = export(old())["DataQuery"]["QueryStatement"]
    assert without == old_query  # off: exactly the 2.1.0 query
    for column in SPLIT_COLUMNS:
        assert column in with_split and column not in without
    # On: the 2.1.0 columns, then the four split columns, from the same table.
    assert columns(with_split) == [*columns(old_query), *SPLIT_COLUMNS]
    assert with_split.endswith(" FROM COST_AND_USAGE_REPORT")
    table = query["TableConfigurations"]["COST_AND_USAGE_REPORT"]
    assert table["INCLUDE_SPLIT_COST_ALLOCATION_DATA"] == {"If": ["SplitData", "TRUE", "FALSE"]}
    old_table = export(old())["DataQuery"]["TableConfigurations"]["COST_AND_USAGE_REPORT"]
    assert {k: v for k, v in table.items() if k != "INCLUDE_SPLIT_COST_ALLOCATION_DATA"} == {
        k: v for k, v in old_table.items() if k != "INCLUDE_SPLIT_COST_ALLOCATION_DATA"
    }


def test_template_fits_the_inline_template_body_limit() -> None:
    """CloudFormation quotas: a template body passed inline (TemplateBody) is at most
    51,200 bytes; quick-create links use a URL (1 MB), but the CLI and the console's
    "upload" path can send it inline."""
    # As git stores it and CI checks it out (LF); a Windows checkout adds a CR per line.
    body = (TEMPLATES / "cloudoptics-access.yaml").read_bytes().replace(b"\r\n", b"\n")
    assert len(body) <= 51_200


def test_export_name_and_cadence_unchanged() -> None:
    new, before = export(load("cloudoptics-access.yaml")), export(old())
    # Name and RefreshCadence force a replacement of the export (CloudFormation reference).
    assert new["Name"] == before["Name"]
    assert new["RefreshCadence"] == before["RefreshCadence"]
    assert new["DestinationConfigurations"] == before["DestinationConfigurations"]


def iam(template: dict[str, Any]) -> dict[str, Any]:
    return {
        name: resource["Properties"]
        for name, resource in template["Resources"].items()
        if resource["Type"].startswith("AWS::IAM::")
    }


def without_guardrail_read(props: dict[str, Any]) -> dict[str, Any]:
    # 2.4.0 adds one billing-role statement for the guardrail check (ADR-026), pinned in
    # tests/test_guardrails_aws.py.
    policies = [
        {
            **p,
            "PolicyDocument": {
                **p["PolicyDocument"],
                "Statement": [
                    s
                    for s in p["PolicyDocument"]["Statement"]
                    if s.get("Sid") != "BudgetGuardrails"
                ],
            },
        }
        for p in props["Policies"]
    ]
    return {**props, "Policies": policies}


def test_no_iam_statement_changed() -> None:
    # Since 2.1.0 only the map role's policy changed (2.3.0, ADR-024 section 1: scaling reads,
    # tests/test_cfn_map_role.py) and the billing role gained one read (2.4.0, ADR-026); the
    # split data opt-in (2.2.0) changed no IAM statement.
    now, before = iam(load("cloudoptics-access.yaml")), iam(old())
    assert now.keys() == before.keys()
    assert now["BillingRole"] != before["BillingRole"]
    now["BillingRole"] = without_guardrail_read(now["BillingRole"])
    assert {k: v for k, v in now.items() if k != "MapRole"} == {
        k: v for k, v in before.items() if k != "MapRole"
    }
    role = {k: v for k, v in now["MapRole"].items() if k != "Policies"}
    assert role == {k: v for k, v in before["MapRole"].items() if k != "Policies"}
    # And nothing else but the export, the version, the new parameter and the map role changed.
    new, previous = load("cloudoptics-access.yaml"), old()
    changed = sorted(
        name
        for name in set(new["Resources"]) | set(previous["Resources"])
        if new["Resources"].get(name) != previous["Resources"].get(name)
    )
    assert changed == ["BillingRole", "CurExport", "MapRole", "Setup"]


# The export check -----------------------------------------------------------------------------


def get_export_response(include: str | None) -> dict[str, Any]:
    tables: dict[str, Any] = {"TIME_GRANULARITY": "HOURLY", "INCLUDE_RESOURCES": "TRUE"}
    if include is not None:
        tables["INCLUDE_SPLIT_COST_ALLOCATION_DATA"] = include
    return {
        "Export": {
            "ExportArn": EXPORT_ARN,
            "Name": "cloudoptics-cur2",
            "DataQuery": {
                "QueryStatement": "SELECT identity_line_item_id FROM COST_AND_USAGE_REPORT",
                "TableConfigurations": {"COST_AND_USAGE_REPORT": tables},
            },
            "DestinationConfigurations": {
                "S3Destination": {
                    "S3Bucket": "cloudoptics-cur-111122223333",
                    "S3Prefix": "cloudoptics",
                    "S3Region": "us-east-1",
                    "S3OutputConfigurations": {
                        "OutputType": "CUSTOM",
                        "Format": "PARQUET",
                        "Compression": "PARQUET",
                        "Overwrite": "OVERWRITE_REPORT",
                    },
                }
            },
            "RefreshCadence": {"Frequency": "SYNCHRONOUS"},
        }
    }


@pytest.mark.parametrize(
    ("include", "expected"), [("TRUE", "on"), ("FALSE", "off"), (None, "off"), ("true", "on")]
)
def test_export_includes_split_reads_documented_shape(include: str | None, expected: str) -> None:
    client, stub = stubbed("bcm-data-exports", "us-east-1", role="billing")
    stub.add_response("get_export", get_export_response(include), {"ExportArn": EXPORT_ARN})
    with stub:
        found = client.get_export(ExportArn=EXPORT_ARN)
    assert split_data.export_includes_split(found) == expected


class Billing:
    """What the billing role's GetExport answers: a response or an error code."""

    def __init__(self) -> None:
        self.include: str | None = "TRUE"
        self.error: str | None = None
        self.assumed: list[tuple[str, str]] = []
        self.calls: list[dict[str, Any]] = []
        self.regions: list[str] = []
        self.configs: list[tuple[str, Any]] = []  # (which call, its botocore Config)
        self.lock = threading.Lock()

    def client(self, service: str, region: str) -> Any:
        assert service == "bcm-data-exports"
        self.regions.append(region)
        client, stub = stubbed(service, region, role="billing")
        if self.error:
            stub.add_client_error("get_export", self.error, self.error, 400)
        else:
            stub.add_response("get_export", get_export_response(self.include))

        def remember(params: dict[str, Any], **_: Any) -> None:
            self.calls.append(dict(params))

        client.meta.events.register("before-parameter-build.*.*", remember)
        stub.activate()
        return client


class Session:
    def __init__(self, billing: Billing) -> None:
        self.billing = billing

    def client(self, service: str, region: str = "us-east-1", **kwargs: Any) -> Any:
        self.billing.configs.append(("exports", kwargs.get("config")))
        return self.billing.client(service, region)


class Factory:
    def __init__(self, billing: Billing) -> None:
        self.billing = billing
        self.assume_error: Exception | None = None

    def assume(self, role_arn: str, external_id: str, name: str, **kwargs: Any) -> Session:
        self.billing.configs.append(("sts", kwargs.get("config")))
        self.billing.assumed.append((role_arn, name))
        if self.assume_error:
            raise self.assume_error
        return Session(self.billing)


@pytest.fixture
def billing():  # type: ignore[no-untyped-def]
    b = Billing()
    factory = Factory(b)
    connectors.set_session_factory(factory)
    yield b, factory
    connectors.set_session_factory(None)


async def exported(client: AsyncClient, login, owner_sql) -> tuple[uuid.UUID, uuid.UUID]:  # type: ignore[no-untyped-def]
    tenant, connection, _ = await mapped(client, login, owner_sql)
    owner_sql(
        "UPDATE cloud_connection SET cur_export_arn = %s, role_arn = %s WHERE id = %s",
        EXPORT_ARN,
        "arn:aws:iam::111122223333:role/CloudopticsBillingReader",
        str(connection),
    )
    return tenant, connection


def split_state(owner_sql, connection: uuid.UUID) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    [row] = owner_sql(
        "SELECT split_export, split_checked_at IS NOT NULL FROM cloud_connection WHERE id = %s",
        str(connection),
    )
    return row


async def test_check_export_uses_billing_role_getexport_only(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, billing, monkeypatch
) -> None:
    b, _ = billing
    monkeypatch.setattr(split_data, "_start_cost", _no_cost)
    tenant, connection = await exported(client, login, owner_sql)
    assert await split_data.check_export(tenant, connection) == "on"
    assert b.assumed == [
        (
            "arn:aws:iam::111122223333:role/CloudopticsBillingReader",
            aws.session_name(tenant, "map-split"),
        )
    ]
    assert b.calls == [{"ExportArn": EXPORT_ARN}]
    assert b.regions == ["us-east-1"]
    assert split_state(owner_sql, connection) == ("on", True)


async def _no_cost(*_: Any) -> None:
    return None


@pytest.mark.parametrize(
    "code", ["AccessDeniedException", "ResourceNotFoundException", "ValidationException"]
)
async def test_check_export_denied_is_unknown(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, billing, monkeypatch, code
) -> None:
    b, _ = billing
    monkeypatch.setattr(split_data, "_start_cost", _no_cost)
    tenant, connection = await exported(client, login, owner_sql)
    b.error = code
    assert await split_data.check_export(tenant, connection) == "unknown"
    assert split_state(owner_sql, connection) == ("unknown", True)


async def test_check_export_without_an_export_or_role_is_unknown_without_call(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, billing, monkeypatch
) -> None:
    b, factory = billing
    monkeypatch.setattr(split_data, "_start_cost", _no_cost)
    tenant, connection, _ = await mapped(client, login, owner_sql)
    assert await split_data.check_export(tenant, connection) == "unknown"
    assert b.assumed == []
    tenant, connection = await exported(client, login, owner_sql)
    factory.assume_error = client_error("AccessDenied", "AssumeRole")
    assert await split_data.check_export(tenant, connection) == "unknown"


async def status_of(tenant: uuid.UUID, connection: uuid.UUID) -> split_data.SplitStatus:
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        return await split_data.status(session, connection)


def split_row(owner_sql, tenant: uuid.UUID, connection: uuid.UUID, kind: str, day: date) -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO cost_split_daily (tenant_id, connection_id, usage_date, billing_period, "
        "provider_account_id, region_id, kind, parent_resource_id, resource_id, service_code, "
        "usage_type, split_cost_usd) VALUES (%s, %s, %s, date_trunc('month', %s::date)::date, "
        "'111122223333', 'us-east-1', %s, 'i-0abc', 'r', 'AmazonECS', 'u', 1)",
        str(tenant),
        str(connection),
        day,
        day,
        kind,
    )


async def test_status_states_off_waiting_on_unknown(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, _ = await mapped(client, login, owner_sql)
    got = await status_of(tenant, connection)
    assert (got.export, got.checked_at, got.state) == (None, None, "off")
    update = "UPDATE cloud_connection SET split_export = %s, split_checked_at = now() WHERE id = %s"
    owner_sql(update, "off", str(connection))
    assert (await status_of(tenant, connection)).state == "off"
    owner_sql(update, "on", str(connection))
    assert (await status_of(tenant, connection)).state == "waiting"
    owner_sql(update, "unknown", str(connection))
    assert (await status_of(tenant, connection)).state == "unknown"
    owner_sql(update, "on", str(connection))
    split_row(owner_sql, tenant, connection, "container", date(2026, 11, 16))
    split_row(owner_sql, tenant, connection, "container", date(2026, 11, 20))
    split_row(owner_sql, tenant, connection, "networking", date(2026, 11, 18))
    got = await status_of(tenant, connection)
    assert got.state == "on"
    assert (got.containers_since, got.networking_since) == (date(2026, 11, 16), date(2026, 11, 18))
    # Rows arriving show the data is on even when a later check could not read the export;
    # an export seen without split data is off whatever rows came before.
    owner_sql(update, "unknown", str(connection))
    assert (await status_of(tenant, connection)).state == "on"
    owner_sql(update, "off", str(connection))
    assert (await status_of(tenant, connection)).state == "off"


async def test_changed_export_defers_cost(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, billing, monkeypatch
) -> None:
    b, _ = billing
    started: list[uuid.UUID] = []

    async def fake_cost(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> None:
        started.append(connection_id)

    monkeypatch.setattr(split_data, "_start_cost", fake_cost)
    tenant, connection = await exported(client, login, owner_sql)
    assert await split_data.check_export(tenant, connection) == "on"
    assert started == [connection]  # never checked -> on
    assert await split_data.check_export(tenant, connection) == "on"
    assert started == [connection]  # unchanged: no new cost run
    b.include = "FALSE"
    assert await split_data.check_export(tenant, connection) == "off"
    assert started == [connection, connection]


async def test_due_for_check_once_a_day(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, connection = await exported(client, login, owner_sql)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        assert await split_data.due_for_check(session, connection)
    owner_sql(
        "UPDATE cloud_connection SET split_export = 'off', split_checked_at = %s WHERE id = %s",
        datetime.now(UTC) - timedelta(hours=2),
        str(connection),
    )
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        assert not await split_data.due_for_check(session, connection)


def test_split_offer_flag_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings.model_fields["costmap_split_offer"].default is False
    assert get_settings().costmap_split_offer is False
    monkeypatch.setenv("CLOUDOPTICS_COSTMAP_SPLIT_OFFER", "true")
    assert Settings().costmap_split_offer is True


async def test_cost_job_checks_once_a_day_only_while_offered(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, billing, monkeypatch
) -> None:
    b, _ = billing
    tenant, connection = await exported(client, login, owner_sql)
    assert await split_data.daily_check(tenant, connection) is None  # offer off: no call
    assert b.assumed == []
    monkeypatch.setattr(get_settings(), "costmap_split_offer", True)
    assert await split_data.daily_check(tenant, connection) == "on"
    assert await split_data.daily_check(tenant, connection) is None  # checked today
    assert len(b.assumed) == 1
