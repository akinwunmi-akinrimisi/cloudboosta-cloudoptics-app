"""The data-location map and the region planner (PRD v2 stage 6a, LOC; ADR-035).

Prices are the real Price List rows of ``fixtures/pricing/price_list_location_6a.json`` (read
25 Dec 2026, fixtures README): Lagos Local Zone and Cape Town EC2 t3.medium and gp2, Cape Town and
Ireland S3 Standard. ``aws_price_rate`` and ``aws_price_miss`` are shared by the test session:
the tests that write them empty them first (as test_price_source.py does).

The captures ``apps/web/src/api/__fixtures__/location.datamap.json`` and
``location.planner.json`` are written here from the real responses; the web checks its types and
the demo's answers against them (``apps/web/src/api/location.test.ts``).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from httpx import AsyncClient
from test_costmap_group_routes import WEB_FIXTURES, stable
from test_cur_rates import add_rates
from test_identity import create_tenant

from cloudoptics.costmap import price_source
from cloudoptics.costmap.options.rates import (
    RateCard,
    bare_usage_type,
    rows_from_price_list,
    strip_region_prefix,
)
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.fx.shown import Shower, decimal_text, round_money
from cloudoptics.location import catalog, datamap, jobs, places, planner, routes
from cloudoptics.platform.settings import Settings, get_settings

D = Decimal
REPO = Path(__file__).resolve().parents[3]
APP_SPEC = REPO / "infra" / "digitalocean" / "app.yaml"
FIXTURE = Path(__file__).parent / "fixtures" / "pricing" / "price_list_location_6a.json"
DOCS: list[dict[str, Any]] = json.loads(FIXTURE.read_text(encoding="utf-8"))
FETCHED = datetime(2026, 12, 25, 6, 0, tzinfo=UTC)
TODAY = date(2026, 12, 25)
ACCOUNT, OTHER = "111122223333", "444455556666"
CPT, LOS, EU = catalog.CAPE_TOWN, catalog.LAGOS, catalog.EUROPE


def _capture(name: str, value: Any) -> None:
    path = WEB_FIXTURES / name
    path.write_text(json.dumps(stable(value, {}), indent=2, sort_keys=True) + "\n", "utf-8")


@pytest.fixture
def location_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "data_location", True)


#: The server's clock in the API tests: the planner takes no date from the reader (review #227
#: round 2 S1), so tests pin the server's own (``routes.server_now``, a dependency).
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


@pytest.fixture
def clock(app: Any) -> Iterator[list[datetime]]:
    now = [NOW]
    app.dependency_overrides[routes.server_now] = lambda: now[0]
    yield now
    app.dependency_overrides.pop(routes.server_now, None)


# --- LOC AC1: built, off by default, nothing reachable while off ---------------------------------


def _spec_keys(node: Any) -> list[str]:
    if isinstance(node, dict):
        found = [str(node["key"])] if "key" in node else []
        return found + [k for child in node.values() for k in _spec_keys(child)]
    if isinstance(node, list):
        return [k for child in node for k in _spec_keys(child)]
    return []


def test_loc_ac1_off_by_default_and_no_deployment_turns_it_on() -> None:
    assert Settings.model_fields["data_location"].default is False
    keys = _spec_keys(yaml.safe_load(APP_SPEC.read_text(encoding="utf-8")))
    assert "CLOUDOPTICS_ENVIRONMENT" in keys  # the walk reads the spec's env lists
    assert "CLOUDOPTICS_DATA_LOCATION" not in keys


async def workspace(
    client: AsyncClient, login: Any, owner_sql: Any, name: str = "Acme Pay"
) -> tuple[str, dict[str, str], str]:
    headers = await login()
    tenant = await create_tenant(client, headers, name=name)
    r = await client.post(
        f"/v1/tenants/{tenant['id']}/connections",
        json={"awsAccountId": ACCOUNT, "accountType": "management"},
        headers=headers,
    )
    assert r.status_code in (200, 201), r.text
    return tenant["id"], headers, r.json()["connection"]["id"]


async def test_loc_ac1_routes_answer_like_a_missing_route_while_off(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    tenant, headers, _ = await workspace(client, login, owner_sql)
    missing = await client.get(f"/v1/tenants/{tenant}/no-such-page", headers=headers)
    assert missing.status_code == 404
    for path in ("location/data-map", "location/planner"):
        got = await client.get(f"/v1/tenants/{tenant}/{path}", headers=headers)
        # The same answer as a route that does not exist; only ``instance`` (the path) differs.
        assert got.json()["instance"] == f"/v1/tenants/{tenant}/{path}"
        assert (got.status_code, got.json() | {"instance": ""}, got.headers["content-type"]) == (
            missing.status_code,
            missing.json() | {"instance": ""},
            missing.headers["content-type"],
        )
    assert (await client.get(f"/v1/tenants/{tenant}", headers=headers)).json()[
        "dataLocation"
    ] is False
    monkeypatch.setattr(get_settings(), "data_location", True)
    assert (await client.get(f"/v1/tenants/{tenant}", headers=headers)).json()["dataLocation"]
    got = await client.get(f"/v1/tenants/{tenant}/location/data-map", headers=headers)
    assert got.status_code == 200
    # Members only, on or off: another person's workspace is not theirs to read.
    stranger = await login()
    got = await client.get(f"/v1/tenants/{tenant}/location/data-map", headers=stranger)
    assert got.status_code in (403, 404)


# --- LOC AC2: the data-location map --------------------------------------------------------------


def test_loc_ac2_lagos_is_a_local_zone_in_nigeria_and_unknowns_have_no_country() -> None:
    lagos = places.place("af-south-1-los-1")
    assert lagos == places.Place(
        "af-south-1-los-1", "Nigeria (Lagos)", "Nigeria", "local_zone", "af-south-1"
    )
    assert places.in_scope(lagos) is True
    assert places.place("af-south-1") is not None
    assert places.place("af-south-1").country == "South Africa"  # type: ignore[union-attr]
    assert places.in_scope(places.place("eu-west-1")) is False
    for unknown in (None, "", "global", "mars-north-1", "af-south-1-nbo-1"):
        assert places.place(unknown) is None and places.in_scope(places.place(unknown)) is None
    # Every Local Zone's parent is a Region on the list.
    for p in places.PLACES.values():
        assert (p.kind == "region") == (p.parent is None)
        assert p.parent is None or places.PLACES[p.parent].kind == "region"
    # As AWS's lists read on 25 Dec 2026: 34 Regions, 43 Local Zone network border groups.
    kinds = [p.kind for p in places.PLACES.values()]
    assert (kinds.count("region"), kinds.count("local_zone")) == (34, 43)


def test_loc_ac2_flags_say_the_country_and_never_compliant() -> None:
    # Neutral words (review #227 item 6): "inside" read as "compliant", and for a Kenyan
    # workspace Nigeria is another country. The scope stays LOC AC2's: Nigeria or Kenya.
    nairobi = places.Place("x-nbo", "Kenya (Nairobi)", "Kenya", "local_zone", "af-south-1")
    assert places.flag(places.place(LOS)) == "In Nigeria"
    assert places.flag(nairobi) == "In Kenya"
    assert places.flag(places.place(EU)) == "Outside Nigeria and Kenya"
    assert places.flag(places.place(CPT)) == "Outside Nigeria and Kenya"
    assert places.flag(None) == "Couldn't tell"
    words = {places.flag(p) for p in places.PLACES.values()}
    assert not any(w.lower().startswith(("inside", "outside nigeria or")) for w in words)


def test_loc_ac2_only_storage_and_database_lines_count() -> None:
    ebs = catalog.Store("Amazon EBS", "storage", "stores")
    assert catalog.store_of("AmazonEC2", "LOS1-EBS:VolumeUsage.gp2") == ebs
    assert catalog.store_of("AmazonEC2", "EBS:SnapshotUsage") == ebs
    assert catalog.store_of("AmazonEC2", "LOS1-BoxUsage:t3.medium") is None
    assert catalog.store_of("AmazonRDS", "EU-InstanceUsage:db.t3.micro").kind == "database"  # type: ignore[union-attr]
    assert catalog.store_of("AWSLambda", "Lambda-GB-Second") is None


def test_loc_ac2_logs_streams_and_recovery_count_as_their_own_group() -> None:
    # CBN FAQ Q3 (read 25 Dec 2026) names "transaction logs", "operational telemetry", "security
    # logs" and "disaster recovery environments". Service codes from the Price List offer index
    # (publication 2026-12-25); CloudWatch only for its Logs usage types (the Cape Town
    # AmazonCloudWatch offer of 17 Dec 2026: "Amazon CloudWatch Logs Storage", "Ingested Logs").
    usage = {
        "AmazonCloudWatch": "AFS1-TimedStorage-ByteHrs",
        "AmazonKinesis": "AFS1-Storage-ShardHour",
        "AmazonMSK": "AFS1-Kafka.Storage.GP2",
        "AmazonLightsail": "AFS1-BundleUsage:2GB",
        "AmazonMCS": "AFS1-TimedStorage-ByteHrs",
        "AmazonTimestream": "AFS1-MagneticStore-ByteHrs",
        "AWSStorageGateway": "AFS1-TimedStorage-ByteHrs",
        "AWSElasticDisasterRecovery": "AFS1-ReplicationServer",
    }
    for code, ut in usage.items():
        found = catalog.store_of(code, ut)
        assert found is not None and found.group == "logs_streams_recovery", code
    for ut in ("AFS1-DataProcessing-Bytes", "AFS1-VendedLog-Bytes", "AFS1-TimedStorage-IA-ByteHrs"):
        assert catalog.store_of("AmazonCloudWatch", ut) is not None, ut
    for ut in ("AFS1-CW:MetricMonitorUsage", "AFS1-CW:AlarmMonitorUsage", "AFS1-CW:Requests"):
        assert catalog.store_of("AmazonCloudWatch", ut) is None, ut
    assert catalog.GROUPS == {
        "stores": "Storage and databases",
        "logs_streams_recovery": "Logs, streams and recovery",
    }


def _line(
    account: str, service: str, region: str | None, usage: str, n: int, d0: date, d1: date
) -> SimpleNamespace:
    return SimpleNamespace(
        account_id=account, service_code=service, region_id=region, usage_type=usage, n=n,
        first=d0, last=d1,
    )  # fmt: skip


def test_loc_ac2_fold_groups_flags_and_traces_each_row() -> None:
    d0, d1 = date(2026, 12, 1), date(2026, 12, 20)
    lines = [
        _line(ACCOUNT, "AmazonRDS", "eu-west-1", "EU-InstanceUsage:db.t3.micro", 20, d0, d1),
        _line(ACCOUNT, "AmazonRDS", "eu-west-1", "EU-RDS:GP2-Storage", 20, d0, d1),
        _line(ACCOUNT, "AmazonEC2", "af-south-1-los-1", "LOS1-EBS:VolumeUsage.gp2", 5, d1, d1),
        _line(ACCOUNT, "AmazonEC2", "af-south-1-los-1", "LOS1-BoxUsage:t3.medium", 9, d0, d1),
        _line(ACCOUNT, "AmazonS3", None, "Requests-Tier1", 3, d0, d0),
        _line(OTHER, "AmazonDynamoDB", "global", "TimedStorage-ByteHrs", 2, d0, d0),
        _line(OTHER, "AmazonS3", "xx-new-1", "XX1-TimedStorage-ByteHrs", 1, d1, d1),
    ]
    resources = [
        SimpleNamespace(account_id=ACCOUNT, service_code="AmazonRDS", region_id="eu-west-1",
                        usage_type="EU-InstanceUsage:db.t3.micro", resource_id="arn:db:one"),
        SimpleNamespace(account_id=ACCOUNT, service_code="AmazonRDS", region_id="eu-west-1",
                        usage_type="EU-RDS:GP2-Storage", resource_id="arn:db:one"),
        SimpleNamespace(account_id=ACCOUNT, service_code="AmazonRDS", region_id="eu-west-1",
                        usage_type="EU-RDS:GP2-Storage", resource_id="arn:db:two"),
        SimpleNamespace(account_id=OTHER, service_code="AmazonRDS", region_id="eu-west-1",
                        usage_type="EU-RDS:GP2-Storage", resource_id="arn:db:elsewhere"),
    ]  # fmt: skip
    rows = datamap.fold(lines, resources)
    got = [(r.account_id, r.service, r.region_id, r.where, r.flag) for r in rows]
    assert got == [
        (ACCOUNT, "Amazon RDS", "eu-west-1", "outside", "Outside Nigeria and Kenya"),
        (OTHER, "Amazon DynamoDB", None, "couldnt_tell", "Couldn't tell"),
        (OTHER, "Amazon S3", "xx-new-1", "couldnt_tell", "Couldn't tell"),
        (ACCOUNT, "Amazon S3", None, "couldnt_tell", "Couldn't tell"),
        (ACCOUNT, "Amazon EBS", "af-south-1-los-1", "inside", "In Nigeria"),
    ]
    assert {r.group for r in rows} == {"stores"}
    rds = rows[0]
    assert (rds.first_day, rds.last_day, rds.bill_rows) == (d0, d1, 40)
    assert rds.usage_types == {"EU-InstanceUsage:db.t3.micro", "EU-RDS:GP2-Storage"}
    assert rds.resource_ids == {"arn:db:one", "arn:db:two"}  # not another account's
    assert rds.place is not None and rds.place.country == "Ireland"
    ebs = rows[-1]
    assert (ebs.bill_rows, ebs.resource_ids, ebs.kind) == (5, set(), "storage")


def _cost(owner_sql: Any, tenant: str, connection: str, day: date, account: str, service: str,
          region: str | None, usage: str, usd: str, qty: str | None = None,
          listed: str | None = None, category: str = "Usage") -> None:  # fmt: skip
    owner_sql(
        "INSERT INTO cost_daily (tenant_id, connection_id, usage_date, billing_period, "
        "provider_account_id, service_code, service_name, service_category, region_id, "
        "usage_type, charge_category, billed_cost_usd, effective_cost_usd, net_cost_usd, "
        "list_cost_usd, usage_quantity, data_version) VALUES (%s, %s, %s, %s, %s, %s, %s, "
        "'Other', %s, %s, %s, %s, %s, %s, %s, %s, 'v1')",
        tenant, connection, day, day.replace(day=1), account, service, service, region, usage,
        category, D(usd), D(usd), D(usd), None if listed is None else D(listed),
        None if qty is None else D(qty),
    )  # fmt: skip


async def test_loc_ac2_ac3_data_map_by_region_and_country(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, location_on
) -> None:
    tenant, headers, connection = await workspace(client, login, owner_sql)
    day = date(2026, 12, 20)
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonRDS", "eu-west-1",
          "EU-RDS:GP2-Storage", "3.10")  # fmt: skip
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonEC2", "af-south-1-los-1",
          "LOS1-EBS:VolumeUsage.gp2", "1.97")  # fmt: skip
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonS3", None, "Requests-Tier1", "0.01")
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonEC2", "eu-west-1",
          "EU-BoxUsage:t3.medium", "9.00")  # fmt: skip
    # Older than the 30 days before the last day with data: not on the map.
    _cost(owner_sql, tenant, connection, day - timedelta(days=30), ACCOUNT, "AmazonRDS",
          "us-east-1", "RDS:GP2-Storage", "1.00")  # fmt: skip
    owner_sql(
        "INSERT INTO cost_resource_daily (tenant_id, connection_id, usage_date, billing_period, "
        "provider_account_id, service_code, region_id, usage_type, resource_id, "
        "effective_cost_usd, usage_quantity) VALUES (%s, %s, %s, %s, %s, 'AmazonRDS', "
        "'eu-west-1', 'EU-RDS:GP2-Storage', 'arn:aws:rds:eu-west-1:111122223333:db:pay', 3.1, 31)",
        tenant, connection, day, day.replace(day=1), ACCOUNT,
    )  # fmt: skip
    # Logs: CloudWatch Logs storage counts, its metrics do not (their own group).
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonCloudWatch", CPT,
          "AFS1-TimedStorage-ByteHrs", "0.40")  # fmt: skip
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonCloudWatch", CPT,
          "AFS1-CW:MetricMonitorUsage", "3.00")  # fmt: skip
    # A tax line names no Region and stores nothing: not a "couldn't tell" row.
    owner_sql(
        "INSERT INTO cost_daily (tenant_id, connection_id, usage_date, billing_period, "
        "provider_account_id, service_code, service_name, service_category, region_id, "
        "usage_type, charge_category, billed_cost_usd, effective_cost_usd, net_cost_usd, "
        "data_version) VALUES (%s, %s, %s, %s, %s, 'AmazonDynamoDB', 'AmazonDynamoDB', "
        "'Other', NULL, NULL, 'Tax', 0.75, 0.75, 0.75, 'v1')",
        tenant, connection, day, day.replace(day=1), ACCOUNT,
    )  # fmt: skip
    # Another workspace's data never shows (row-level security).
    other, _, other_connection = await workspace(client, login, owner_sql, name="Other")
    _cost(owner_sql, other, other_connection, day, ACCOUNT, "AmazonDynamoDB", "eu-west-2",
          "EUW2-TimedStorage-ByteHrs", "5.00")  # fmt: skip

    r = await client.get(f"/v1/tenants/{tenant}/location/data-map", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["notice"] == routes.NOTICE
    assert (body["firstDay"], body["lastDay"]) == ("2026-11-21", "2026-12-20")
    assert (body["outside"], body["couldntTell"], body["inside"]) == (2, 1, 1)
    groups = [(g["key"], g["label"]) for g in body["groups"]]
    assert groups == [
        ("stores", "Storage and databases"),
        ("logs_streams_recovery", "Logs, streams and recovery"),
    ]
    stores, logs = body["groups"]
    rows = [(x["service"], x["regionId"], x["where"], x["flag"]) for x in stores["rows"]]
    assert rows == [
        ("Amazon RDS", "eu-west-1", "outside", "Outside Nigeria and Kenya"),
        ("Amazon S3", None, "couldnt_tell", "Couldn't tell"),
        ("Amazon EBS", "af-south-1-los-1", "inside", "In Nigeria"),
    ]
    [cw] = logs["rows"]
    assert (cw["service"], cw["kind"], cw["usageTypes"]) == (
        "Amazon CloudWatch Logs", "logs", ["AFS1-TimedStorage-ByteHrs"]
    )  # fmt: skip
    rds, s3, ebs = stores["rows"]
    assert rds["place"] == {
        "code": "eu-west-1", "name": "Europe (Ireland)", "country": "Ireland",
        "kind": "region", "parent": None, "parentName": None,
    }  # fmt: skip
    pay = "arn:aws:rds:eu-west-1:111122223333:db:pay"
    assert (rds["resources"], rds["resourceIds"]) == (1, [pay])
    assert (rds["firstDay"], rds["lastDay"], rds["billRows"]) == ("2026-12-20", "2026-12-20", 1)
    assert rds["usageTypes"] == ["EU-RDS:GP2-Storage"] and rds["accountId"] == ACCOUNT
    assert s3["place"] is None and s3["resources"] is None
    assert ebs["place"]["country"] == "Nigeria" and ebs["place"]["parent"] == "af-south-1"
    assert ebs["place"]["parentName"] == "Africa (Cape Town)"
    # LOC AC3: the rule texts ride along (see the next test).
    assert [x["key"] for x in body["rules"]] == [x.key for x in catalog.RULES]
    _capture("location.datamap.json", body)


async def test_loc_ac2_an_empty_workspace_has_an_empty_map(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, location_on
) -> None:
    tenant, headers, _ = await workspace(client, login, owner_sql)
    body = (await client.get(f"/v1/tenants/{tenant}/location/data-map", headers=headers)).json()
    assert (body["firstDay"], body["groups"], body["inside"], body["outside"]) == (None, [], 0, 0)


# --- LOC AC3: information, not legal advice; links only to texts we have read --------------------

OFFICIAL = ("https://www.cbn.gov.ng/", "https://ndpc.gov.ng/", "https://www.odpc.go.ke/")


def test_loc_ac3_links_only_rule_texts_read_from_their_official_source() -> None:
    out = routes.rules_out()
    assert [r.key for r in out] == [r.key for r in catalog.RULES]
    read = [r for r in out if r.reviewed]
    assert {r.key for r in read} == {
        "cbn-2026-06-15", "cbn-faq", "ndpa-2023", "ke-dpa-2019", "ke-regs-2021",
    }  # fmt: skip
    for r in read:
        assert r.url is not None and r.url.startswith(OFFICIAL), r.key
        assert r.read_on == date(2026, 12, 25) and r.says
    # A text found but not read is listed, says "not yet reviewed" (web) and links nowhere.
    unread = [r for r in out if not r.reviewed]
    assert [r.key for r in unread] == ["ndpa-gaid-2025"]
    assert all(r.url is None and r.read_on is None and r.says is None for r in unread)


#: Review #227 item 8: paraphrases checked against the texts (dl copies read 25 Dec 2026), the
#: quoted words verbatim.
SAYS = {
    "cbn-2026-06-15": (
        "Paragraph 2: 'All Financial Institutions and participants facilitating payments within "
        "Nigeria shall ensure that payments transaction data generated within Nigeria are stored "
        "and managed in Nigeria'; affected financial institutions must fully comply from "
        "1 January 2027. Addressed to banks, payment service providers and other licensed "
        "operators in the Nigerian payments system."
    ),
    "cbn-faq": (
        "Question 7: 'Backup environments, disaster recovery sites, archives, business "
        "continuity repositories, and replicated databases should all be located within "
        "Nigeria.' The FAQ says it does not override the circular or any applicable law."
    ),
    "ndpa-2023": (
        "Section 41: a data controller or processor shall not transfer personal data from "
        "Nigeria to another country unless the recipient is subject to a law, binding corporate "
        "rules, contractual clauses, code of conduct or certification giving an adequate level "
        "of protection, or a section 43 condition applies; the basis and the adequacy must be "
        "recorded."
    ),
    "ke-dpa-2019": (
        "Sections 48-49: personal data may leave Kenya only with proof to the Data Commissioner "
        "of appropriate safeguards or where necessary for a listed purpose; sensitive personal "
        "data only with the data subject's consent and confirmed safeguards. Section 50: the "
        "Cabinet Secretary may prescribe, for strategic interests of the state or protection of "
        "revenue, processing done only through a server or data centre in Kenya."
    ),
    "ke-regs-2021": (
        "Regulation 26: personal data processed for strategic interests of the state, which "
        "include civil registration, elections, public finance systems, protected computer "
        "systems, basic education and primary or secondary health care, shall be processed "
        "through a server and data centre in Kenya, or at least one serving copy stored in a "
        "data centre in Kenya."
    ),
}


def test_loc_ac3_rule_summaries_are_checked_paraphrases() -> None:
    read = {r.key: r for r in catalog.RULES if r.says is not None}
    assert {k: r.says for k, r in read.items()} == SAYS
    assert all(r.read_on == date(2026, 12, 25) for r in read.values())
    # The FAQ carries no date of its own: titled by its own heading only.
    faq = read["cbn-faq"]
    assert faq.title == (
        "Frequently asked questions and answers on the data localisation circular issued on "
        "June 15, 2026"
    )
    assert "quotation" not in (catalog.__doc__ or "") and "paraphrase" in (catalog.__doc__ or "")


def test_loc_ac3_the_notice_says_information_only_on_both_cards() -> None:
    assert routes.NOTICE == (
        "Information only, not legal advice. This shows where your AWS bills say your storage, "
        "databases, logs and backups are, and extracts from rule texts we have read. It does "
        "not say whether a rule applies to you or whether you comply. Ask a lawyer."
    )
    for model in (routes.DataMapOut, routes.PlannerOut):
        assert "notice" in model.model_fields, model


def test_loc_ac3_a_rule_without_a_read_date_is_never_linked(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    half = catalog.Rule("x", "A rule", "Someone", "https://example.org/x.pdf", None, "It says")
    monkeypatch.setattr(catalog, "RULES", (half,))
    [got] = routes.rules_out()
    assert (got.reviewed, got.url, got.says) == (False, None, None)


# --- The region planner: prices ------------------------------------------------------------------


def card(*groups: tuple[str, str], today: date = TODAY) -> RateCard:
    rows = []
    for service, region in groups:
        docs = [
            json.dumps(d)
            for d in DOCS
            if d["serviceCode"] == service and d["product"]["attributes"]["regionCode"] == region
        ]
        assert docs, (service, region)
        rows += rows_from_price_list(service, region, docs, FETCHED)
    return RateCard(rows=rows, spot=[], today=today)


def everything(c: RateCard) -> dict[tuple[str, str, str], str]:
    """Every usage type ``c`` holds, as if its own ref had been fetched in full under the card's
    version (``aws_price_listed``)."""
    return {
        price_source.ref_key(planner.ref_for(r.service, r.attrs["usagetype"]), r.region): r.version
        for r in c.rows
    }


def cache(
    c: RateCard,
    misses: dict[tuple[str, str, str], price_source.Miss] | None = None,
    listed: dict[tuple[str, str, str], str] | None = None,
) -> planner.Cache:
    return planner.Cache(c, misses or {}, everything(c) if listed is None else listed)


def line(usage: str, region: str | None, qty: str | None, usd: str | None,
         service: str = "AmazonEC2", account: str = ACCOUNT) -> planner.Line:  # fmt: skip
    return planner.Line(
        account, service, region, usage, None if qty is None else D(qty),
        None if usd is None else D(usd),
    )  # fmt: skip


def est(c: planner.Cache, ln: planner.Line, where: str, wanted: set[Any] | None = None,
        retry_before: datetime | None = None) -> planner.Estimate:  # fmt: skip
    return planner.estimate(c, ln, where, set() if wanted is None else wanted, retry_before)


EC2_BOTH = (("AmazonEC2", LOS), ("AmazonEC2", CPT))
LINUX_LAGOS = line("LOS1-BoxUsage:t3.medium", LOS, "720", "44.928")  # 720 h at 0.0624
WINDOWS_LAGOS = line("LOS1-BoxUsage:t3.medium", LOS, "100", "8.08")  # 0.0808: licence included
LINUX_CPT, WINDOWS_BOX_CPT, LINUX_LOS = "5A8S6AQDYN9B6SYM", "J6RYCBMPN2NRJDT4", "KCM2CP8D46E9QZS2"


def test_6a_2_lagos_usage_type_prefix_is_known() -> None:
    assert bare_usage_type("LOS1-BoxUsage:t3.medium") == "boxusage:t3.medium"
    assert strip_region_prefix("LOS1-EBS:VolumeUsage.gp2") == "EBS:VolumeUsage.gp2"
    every = {d["product"]["attributes"]["usagetype"] for d in DOCS}
    assert all(bare_usage_type(u) != u.lower() for u in every)


def test_6a_2_linux_in_lagos_priced_in_cape_town_by_its_own_rate() -> None:
    # Lagos lists four t3.medium products at 0.0624 (Linux, Windows "box", Windows SQL Web
    # "box", Windows bring-your-own-licence); Cape Town lists the first three at 0.0542 and no
    # BYOL product. One price wherever they are listed: 720 h x 0.0542.
    wanted: set[tuple[str, str, str]] = set()
    got = est(cache(card(*EC2_BOTH)), LINUX_LAGOS, CPT, wanted)
    assert got == planner.Estimate(D("720") * D("0.0542000000"), priced_in=CPT)
    assert got.usd == D("39.024") and wanted == set()
    # At its own location the bill's own list cost is the price.
    assert est(cache(card(*EC2_BOTH)), LINUX_LAGOS, LOS, wanted).usd == D("44.928")


def test_6a_2_windows_licence_included_is_told_apart_by_its_rate() -> None:
    got = est(cache(card(*EC2_BOTH)), WINDOWS_LAGOS, CPT)
    assert got.usd == D("100") * D("0.0726") == D("7.26")
    # A rate no product lists: never a guess.
    odd = line("LOS1-BoxUsage:t3.medium", LOS, "100", "7.00")
    assert est(cache(card(*EC2_BOTH)), odd, CPT) == planner.Estimate(None, "unknown_product")
    # No quantity to divide by: no rate, so no product (never a division by zero).
    none = line("LOS1-BoxUsage:t3.medium", LOS, "0", "7.00")
    assert est(cache(card(*EC2_BOTH)), none, CPT) == planner.Estimate(None, "unknown_product")
    # Fetched in full, and AWS lists no such product where the line runs: it can't be told.
    full = card(*EC2_BOTH)
    gone = [r for r in full.rows if r.region != LOS or "BoxUsage" not in r.attrs["usagetype"]]
    got = est(cache(RateCard(gone, [], TODAY), listed=everything(full)), WINDOWS_LAGOS, CPT)
    assert got == planner.Estimate(None, "unknown_product")


def test_6a_2_the_billed_rate_matches_a_product_within_half_a_percent() -> None:
    # 0.0624 x 1.004 is the Linux family's rate (AWS rounds both sides); 0.0624 x 1.006 is no
    # product's. A 10x wider match would price the second as Linux.
    near = line("LOS1-BoxUsage:t3.medium", LOS, "720", str(D("44.928") * D("1.004")))
    off = line("LOS1-BoxUsage:t3.medium", LOS, "720", str(D("44.928") * D("1.006")))
    assert D("0.005") == planner.RATE_MATCH
    assert est(cache(card(*EC2_BOTH)), near, CPT).usd == D("39.024")
    assert est(cache(card(*EC2_BOTH)), off, CPT).reason == "unknown_product"


def test_6a_2_products_one_rate_can_be_that_cost_apart_there_get_no_figure() -> None:
    # Were Cape Town's Windows "box" t3.medium priced apart from Linux, the bill's one Lagos
    # rate could be either: no figure, never the cheaper one.
    apart = [
        replace(r, usd=D("0.0600")) if (r.region, r.sku) == (CPT, WINDOWS_BOX_CPT) else r
        for r in card(*EC2_BOTH).rows
    ]
    got = est(cache(RateCard(apart, [], TODAY)), LINUX_LAGOS, CPT)
    assert got == planner.Estimate(None, "several_prices")


def test_6a_2_one_product_at_home_is_found_among_several_there() -> None:
    # A usage type can name one product where the line runs and several where it could move:
    # what tells them apart there (operating system, licence, operation) finds it.
    only_linux = [r for r in card(*EC2_BOTH).rows if r.region != LOS or r.sku == LINUX_LOS]
    got = est(cache(RateCard(only_linux, [], TODAY)), LINUX_LAGOS, CPT)
    assert got == planner.Estimate(D("720") * D("0.0542"), priced_in=CPT)


def test_6a_2_a_partly_cached_usage_type_is_never_taken_for_the_whole() -> None:
    # S5b caches EC2 by narrow refs (Linux, Shared, NA, Used: ec2_on_demand.yaml), and the cache
    # is shared. Cape Town holding only Linux t3.medium must not price a Windows line as Linux
    # (5.42 for 100 h; Windows licence included is 7.26 there): until Cape Town's t3.medium has
    # been fetched in full, it is "not fetched yet", and asked for.
    full = card(*EC2_BOTH)
    narrow = [r for r in full.rows if r.region != CPT or r.sku == LINUX_CPT]
    partial = RateCard(narrow, [], TODAY)
    lagos_only = {k: v for k, v in everything(partial).items() if k[1] == LOS}
    wanted: set[tuple[str, str, str]] = set()
    got = est(cache(partial, listed=lagos_only), WINDOWS_LAGOS, CPT, wanted)
    assert got == planner.Estimate(None, "not_cached")
    assert wanted == {("AmazonEC2", "BoxUsage:t3.medium", CPT)}
    # Fetched in full: the Windows price, like with like.
    assert est(cache(full), WINDOWS_LAGOS, CPT).usd == D("7.26")
    # The same at home: Lagos holding only Linux can't say which product the line is.
    home_narrow = RateCard(
        [r for r in full.rows if r.region != LOS or r.sku == LINUX_LOS], [], TODAY
    )
    cpt_only = {k: v for k, v in everything(full).items() if k[1] == CPT}
    wanted.clear()
    got = est(cache(home_narrow, listed=cpt_only), WINDOWS_LAGOS, CPT, wanted)
    assert got == planner.Estimate(None, "not_cached")
    assert wanted == {("AmazonEC2", "BoxUsage:t3.medium", LOS)}
    # A marker from an older Price List version says nothing about the current one.
    old = {k: "20250101000000" for k in everything(full)}
    assert est(cache(full, listed=old), WINDOWS_LAGOS, CPT).reason == "not_cached"


def test_6a_2_one_product_usage_type_and_tiers() -> None:
    gp2 = line("LOS1-EBS:VolumeUsage.gp2", LOS, "100", "19.70")
    assert est(cache(card(*EC2_BOTH)), gp2, CPT).usd == D("13.09")
    # S3 Standard is tiered: 51,200 GB-Mo at 0.023 then 8,800 at 0.022 in Ireland, never the
    # first tier for all of it. Its blended rate names no tier: one product is the product.
    s3 = line("AFS1-TimedStorage-ByteHrs", CPT, "60000", "1633.44", service="AmazonS3")
    both_s3 = cache(card(("AmazonS3", CPT), ("AmazonS3", EU)))
    eu = est(both_s3, s3, EU)
    assert eu.usd == D("51200") * D("0.023") + D("8800") * D("0.022") == D("1371.2")
    # Lagos has no S3: it runs in Africa (Cape Town), where this line already is.
    assert est(both_s3, s3, LOS) == planner.Estimate(D("1633.44"), priced_in=CPT)


def test_6a_2_couldnt_price_is_never_zero_and_says_why() -> None:
    wanted: set[tuple[str, str, str]] = set()
    lagos_only = cache(card(("AmazonEC2", LOS)))
    # Europe's prices aren't cached: asked for.
    assert est(lagos_only, LINUX_LAGOS, EU, wanted) == planner.Estimate(None, "not_cached")
    assert ("AmazonEC2", "BoxUsage:t3.medium", EU) in wanted
    # Cape Town cached but not the line's own Lagos rows: those are asked for.
    wanted.clear()
    got = est(cache(card(("AmazonEC2", CPT))), LINUX_LAGOS, CPT, wanted)
    assert got.reason == "not_cached" and wanted == {("AmazonEC2", "BoxUsage:t3.medium", LOS)}
    # No list cost on the bill (older exports): nothing to compare.
    none = line("LOS1-BoxUsage:t3.medium", LOS, "720", None)
    assert est(cache(card(*EC2_BOTH)), none, CPT).reason == "no_list_cost"
    # A list cost but no quantity: its own reason, and its own place still prices it.
    no_qty = line("LOS1-BoxUsage:t3.medium", LOS, None, "44.928")
    assert est(cache(card(*EC2_BOTH)), no_qty, CPT).reason == "no_quantity"
    assert planner.REASON_TEXT["no_quantity"] != planner.REASON_TEXT["no_list_cost"]
    assert est(cache(card(*EC2_BOTH)), no_qty, LOS).usd == D("44.928")
    # MemoryDB: AWS lists no MemoryDB price in Cape Town, nor in Lagos (it would run there).
    memdb = line("EU-NodeUsage:db.r6g.large", EU, "720", "300", service="AmazonMemoryDB")
    for where in (CPT, LOS):
        assert est(cache(card(*EC2_BOTH)), memdb, where).reason == "not_offered"
    # Stale prices: asked again.
    wanted.clear()
    gp2 = line("LOS1-EBS:VolumeUsage.gp2", LOS, "100", "19.70")
    old = cache(card(*EC2_BOTH, today=TODAY + timedelta(days=40)))
    assert est(old, gp2, CPT, wanted).reason == "stale" and wanted


def test_6a_2_a_ref_aws_lists_none_for_is_asked_again_after_a_week() -> None:
    gp2 = line("LOS1-EBS:VolumeUsage.gp2", LOS, "100", "19.70")
    key = price_source.ref_key(planner.ref_for("AmazonEC2", gp2.usage_type), EU)
    now = datetime(2026, 12, 25, 9, tzinfo=UTC)
    week_ago = now - timedelta(days=price_source.MISS_RETRY_DAYS)
    for looked, asked in ((now - timedelta(days=1), False), (now - timedelta(days=8), True)):
        wanted: set[tuple[str, str, str]] = set()
        misses = {key: price_source.Miss("no_product", looked)}
        got = est(cache(card(*EC2_BOTH), misses), gp2, EU, wanted, retry_before=week_ago)
        assert got.reason == "aws_lists_none" and bool(wanted) is asked
    # A fetch refused as a partial new version listed nothing either way: not fetched yet.
    misses = {key: price_source.Miss("partial_version", now - timedelta(days=1))}
    got = est(cache(card(*EC2_BOTH), misses), gp2, EU, set(), retry_before=week_ago)
    assert got.reason == "not_cached"


def test_6a_2_compare_sums_what_it_priced_and_counts_the_rest() -> None:
    lines = [
        LINUX_LAGOS,
        line("LOS1-EBS:VolumeUsage.gp2", LOS, "100", "19.70"),
        line("LOS1-BoxUsage:t3.medium", LOS, "720", None),  # no list cost
        line("Global-Requests", None, "5", "2.50", service="AmazonRoute53"),
    ]
    got = planner.compare(lines, cache(card(*EC2_BOTH)))
    assert (got.no_region.lines, got.no_region.unlisted, got.no_region.usd) == (1, 0, D("2.50"))
    plans = {p.location: p for p in got.plans}
    cpt = plans[CPT]
    assert (cpt.priced, cpt.couldnt.lines, cpt.couldnt.unlisted) == (2, 1, 1)
    assert cpt.current_usd == D("44.928") + D("19.70")
    assert cpt.estimated_usd == D("39.024") + D("13.09")
    assert cpt.difference_usd == cpt.estimated_usd - cpt.current_usd
    eu = plans[EU]
    assert (eu.priced, eu.couldnt.lines, eu.difference_usd) == (0, 3, None)  # never 0
    # One of the three has no list cost on the bill: no sum, never the other two's as if whole.
    assert (eu.couldnt.unlisted, eu.couldnt.usd) == (1, None)
    assert ("AmazonEC2", "EBS:VolumeUsage.gp2", EU) in got.wanted


def test_6a_2_a_sum_missing_a_list_cost_is_no_figure() -> None:
    cpt_ec2 = cache(card(("AmazonEC2", CPT)))
    # Every line missing its list cost: counted, never 0.00.
    only = [
        line("AFS1-BoxUsage:t3.medium", CPT, "720", None),
        line("HostedZone", None, "1", None, service="AmazonRoute53"),
    ]
    got = planner.compare(only, cpt_ec2)
    eu = {p.location: p for p in got.plans}[EU]
    assert (eu.couldnt.lines, eu.couldnt.unlisted, eu.couldnt.usd) == (1, 1, None)
    assert (got.no_region.lines, got.no_region.unlisted, got.no_region.usd) == (1, 1, None)
    # Some missing: the rest is not shown as if it were the whole.
    mixed = [
        *only,
        line("AFS1-BoxUsage:t3.large", CPT, "10", "5.00"),
        line("Queries", None, "9", "0.50", service="AmazonRoute53"),
    ]
    got = planner.compare(mixed, cpt_ec2)
    eu = {p.location: p for p in got.plans}[EU]
    assert (eu.couldnt.lines, eu.couldnt.unlisted, eu.couldnt.usd) == (2, 1, None)
    assert (got.no_region.lines, got.no_region.unlisted, got.no_region.usd) == (2, 1, None)
    # None missing: the whole sum.
    whole = planner.compare([mixed[2], mixed[3]], cpt_ec2)
    eu = {p.location: p for p in whole.plans}[EU]
    assert (eu.couldnt.lines, eu.couldnt.usd, whole.no_region.usd) == (1, D("5.00"), D("0.50"))


def test_6a_2_the_difference_is_the_shown_figures_own() -> None:
    # Review #227 item 13: 0.015 shows as 0.02 and 0.024 as 0.02 (half to even); the difference
    # shown is 0.00, never 0.009 rounded on its own (0.01), so Now - There adds up on the card.
    plan = planner.Plan(CPT, current_usd=D("0.015"), estimated_usd=D("0.024"), priced=1)
    got = routes._location(Shower("USD", None), plan)
    assert got.now is not None and got.estimated is not None and got.difference is not None
    assert (got.now.amount, got.estimated.amount, got.difference.amount) == ("0.02", "0.02", "0.00")
    empty = routes._location(Shower("USD", None), planner.Plan(CPT))
    assert (empty.now, empty.estimated, empty.difference) == (None, None, None)


def test_6a_2_lagos_says_which_lines_it_priced_in_cape_town() -> None:
    s3 = line("AFS1-TimedStorage-ByteHrs", CPT, "60000", "1633.44", service="AmazonS3")
    got = planner.compare([s3, LINUX_LAGOS], cache(card(*EC2_BOTH)))
    plans = {p.location: p for p in got.plans}
    # Lagos has no S3: its "there" holds the S3 line at Cape Town's price, and says so.
    assert (plans[LOS].priced, plans[LOS].elsewhere) == (2, {CPT: 1})
    assert plans[CPT].elsewhere == {} and plans[EU].elsewhere == {}


def test_6a_2_only_the_costliest_lines_are_compared() -> None:
    lines = [
        line(f"LOS1-BoxUsage:t3.n{i}", LOS, "1", str(100 + i)) for i in range(planner.MAX_LINES + 2)
    ]
    got = planner.compare(lines, cache(card(*EC2_BOTH)))
    assert len(got.lines) == planner.MAX_LINES
    assert (got.not_compared.lines, got.not_compared.usd) == (2, D("100") + D("101"))
    assert got.lines[0].list_usd == D(100 + planner.MAX_LINES + 1)


def test_6a_2_a_partial_sum_is_no_sum() -> None:
    row = SimpleNamespace(account_id=ACCOUNT, service_code="AmazonEC2", region_id="global",
                          usage_type="X", quantity=D("5"), list_usd=D("2"), n=3, listed=2,
                          measured=3)  # fmt: skip
    [got] = planner.lines_from([row])
    assert (got.region_id, got.quantity, got.list_usd) == (None, D("5"), None)


def test_6a_2_availability_from_the_sources_read() -> None:
    assert catalog.availability(LOS, "ec2")[0] == "here"
    assert catalog.availability(LOS, "rds") == ("parent", catalog.SOURCE_LAGOS)
    assert catalog.availability(LOS, "memorydb")[0] == "no"
    assert catalog.availability(CPT, "memorydb")[0] == "no"
    assert catalog.availability(EU, "memorydb")[0] == "here"
    assert catalog.availability(EU, "AmazonLightsail")[0] == "couldnt_check"
    assert catalog.family_of("AmazonEC2", "LOS1-EBS:VolumeUsage.gp2") == "ebs"
    assert catalog.family_of("AmazonEC2", "AFS1-NatGateway-Hours") == "nat"
    assert catalog.family_of("AmazonEC2", "AFS1-DataTransfer-Out-Bytes") == "data_transfer"


def test_6a_2_lagos_keeps_ebs_snapshots_in_cape_town() -> None:
    # EBS user guide, "Local snapshots in Local Zones" (read 25 Dec 2026): "By default, snapshots
    # of Amazon EBS volumes in a Local Zone are stored in Amazon S3 in the parent Region", and
    # local snapshots need a zone with S3, which Lagos does not offer.
    assert catalog.availability(LOS, "ebs") == (
        "here", "gp2 disks only; snapshots are kept in Africa (Cape Town)"
    )  # fmt: skip
    assert catalog.family_of("AmazonEC2", "LOS1-EBS:SnapshotUsage") == "ebs_snapshot"
    assert catalog.family_of("AmazonEC2", "AFS1-EBS:SnapshotArchiveStorage") == "ebs_snapshot"
    assert catalog.availability(LOS, "ebs_snapshot") == ("parent", catalog.SOURCE_SNAPSHOTS)
    assert "Africa (Cape Town)" in catalog.SOURCE_SNAPSHOTS
    assert catalog.availability(CPT, "ebs_snapshot")[0] == "here"
    snap = line("AFS1-EBS:SnapshotUsage", CPT, "100", "5.00")
    assert est(cache(card(*EC2_BOTH)), snap, LOS) == planner.Estimate(D("5.00"), priced_in=CPT)


def test_6a_2_the_locations_say_what_must_be_enabled_first() -> None:
    # Accounts reference, "Enable or disable AWS Regions" (read 25 Dec 2026): af-south-1 is an
    # opt-in Region, eu-west-1 a default one; Local Zones user guide: opt in to the zone.
    assert "enable" in catalog.WHY[CPT].text.lower()
    assert "opt in" in catalog.WHY[LOS].text.lower()
    assert "Africa (Cape Town)" in catalog.WHY[LOS].text
    assert "on by default" in catalog.WHY[EU].text.lower()


def test_6a_2_why_each_location_says_only_what_its_sources_say() -> None:
    # Review #227 round 2 S3: Cape Town is not the nearest Region to Lagos or Nairobi by
    # distance, and Ireland's lowest prices were S3 Standard's only. Each claim now is one its
    # dated sources support: AWS's Regions list (34 Regions, one in Africa), its Local Zones
    # (Lagos the only zone in Nigeria), and the S3 offer files (Price List of 14 Dec 2026).
    assert catalog.WHY[CPT].text.startswith("The only AWS Region in Africa")
    assert catalog.WHY[LOS].text.startswith("The only AWS Region or Local Zone in Nigeria")
    assert catalog.WHY[EU].text.startswith("Lowest S3 Standard list prices of those compared")
    for why in catalog.WHY.values():
        assert "nearest" not in why.text and why.sources
        for source in why.sources:
            assert source.url.startswith("https://") and source.read_on == date(2026, 12, 25)
    # The same lists in the places this app reads: one Region in Africa, one place in Nigeria.
    africa = [p.code for p in places.PLACES.values() if p.name.startswith("Africa")]
    assert africa == [CPT]
    assert [p.code for p in places.PLACES.values() if p.country == "Nigeria"] == [LOS]


def _product(template: Any, region: str, sku: str, usd: str, os: str) -> Any:
    return replace(template, region=region, sku=sku, usd=D(usd),
                   attrs={**template.attrs, "operatingSystem": os})  # fmt: skip


def _two_products(home_linux: str) -> planner.Cache:
    """A usage type with two single-rate products at home (Lagos) and in Cape Town."""
    [template] = [r for r in card(("AmazonEC2", LOS)).rows if r.sku == LINUX_LOS]
    rows = [
        _product(template, LOS, "HOME-LINUX", home_linux, "Linux"),
        _product(template, LOS, "HOME-WIN", "3.00", "Windows"),
        _product(template, CPT, "CPT-LINUX", "1.50", "Linux"),
        _product(template, CPT, "CPT-WIN", "2.50", "Windows"),
    ]
    return cache(RateCard(rows, [], TODAY))


def test_6a_2_the_rate_match_boundary_is_half_a_percent_inclusive() -> None:
    # Review #227 round 2 N1: billed 2.00 a unit against a product at 2.01 is exactly 0.5% of
    # the billed rate apart: the product. 1.9999 a unit is past it: no product.
    at = line("LOS1-BoxUsage:t3.medium", LOS, "100", "200.00")
    assert est(_two_products("2.01"), at, CPT) == planner.Estimate(D("150.00"), priced_in=CPT)
    past = line("LOS1-BoxUsage:t3.medium", LOS, "100", "199.99")
    assert est(_two_products("2.01"), past, CPT) == planner.Estimate(None, "unknown_product")


def test_6a_2_a_lone_single_rate_product_must_still_be_the_billed_rate() -> None:
    # Review #227 round 2 S5: only a lone *tiered* product is taken without its rate (a blended
    # rate names no tier). Lagos holding one single-rate product (Linux, 0.0624), fetched in
    # full, never prices a Windows line (0.0808 a unit) as Linux (5.42 in Cape Town).
    only_linux = [r for r in card(*EC2_BOTH).rows if r.region != LOS or r.sku == LINUX_LOS]
    lone = cache(RateCard(only_linux, [], TODAY))
    assert est(lone, WINDOWS_LAGOS, CPT) == planner.Estimate(None, "unknown_product")
    assert est(lone, LINUX_LAGOS, CPT).usd == D("39.024")  # its own rate: the product


def _cur(rows: list[dict[str, Any]]) -> Any:
    import pyarrow as pa

    base = {
        "identity_time_interval": "2026-12-20T00:00:00Z/2026-12-21T00:00:00Z",
        "bill_payer_account_id": ACCOUNT,
        "line_item_usage_account_id": ACCOUNT,
        "line_item_usage_start_date": datetime(2026, 12, 20, tzinfo=UTC),
        "line_item_usage_end_date": datetime(2026, 12, 20, 1, tzinfo=UTC),
        "line_item_currency_code": "USD",
        "line_item_product_code": "AmazonEC2",
        "product_servicecode": "AmazonEC2",
        "line_item_usage_type": "LOS1-BoxUsage:t3.medium",
        "line_item_operation": "RunInstances",
        "line_item_availability_zone": "af-south-1-los-1a",
        "product_region_code": "af-south-1",
    }
    full = [base | r for r in rows]
    return pa.Table.from_pylist(full).to_batches()[0]


def _planner_lines(daily: list[Any]) -> list[planner.Line]:
    """``planner.USAGE_LINES`` over ``cost_daily`` rows: Usage only, by account, service, Region
    and usage type, a sum with a missing value being none."""
    groups: dict[tuple[Any, ...], list[Any]] = {}
    for r in daily:
        if r.charge_category == "Usage":
            key = (r.account_id, r.service_code, r.region_id, r.usage_type)
            groups.setdefault(key, []).append(r)
    return planner.lines_from([
        SimpleNamespace(
            account_id=k[0], service_code=k[1], region_id=k[2], usage_type=k[3],
            quantity=sum((r.usage_quantity or D(0) for r in rs), D(0)),
            list_usd=sum((r.list_cost or D(0) for r in rs), D(0)), n=len(rs),
            listed=sum(r.list_cost is not None for r in rs),
            measured=sum(r.usage_quantity is not None for r in rs),
        )
        for k, rs in groups.items()
    ])  # fmt: skip


@pytest.mark.parametrize(
    ("negation_amount", "own_row"), [("-1.5", False), ("1.5", False), ("-1.5", True)]
)
def test_6a_2_savings_plan_negation_lines_are_not_usage(
    negation_amount: str, own_row: bool
) -> None:
    # Review #227 round 2 N8. CUR line item types (table-dictionary-cur2-line-item.html, read
    # 25 Dec 2026): "SavingsPlanCoveredUsage: Any On-Demand cost that is covered by your Savings
    # Plan. Savings Plan covered usage line items are offset by the corresponding Savings Plan
    # negation items"; "SavingsPlanNegation - Any offset cost through your Savings Plan
    # benefit". The Savings Plans page's example (cur-sp.html, read 25 Dec 2026) bills 1 and
    # 0.5 covered hours and a negation of UsageAmount -1.5, as the cur-fixture generator writes
    # it since FIXTURE-SP (it repeated the covered amount, +1.5, before; a bill in that shape
    # must still read the same). Either way the negation is no usage and has no list cost of
    # its own: the planner's 3.5 hours at 0.0624 are Linux, never 2 or 5 hours at another rate.
    # ``own_row``: the negation in a daily row of its own (here the next day; in a bill, a tag
    # set of its own): its list cost is 0, not missing, so the line keeps its list cost.
    from cloudoptics.ingestion.aggregate import DailyAggregator
    from cloudoptics.ingestion.focus import normalise

    batch = _cur([
        {"identity_line_item_id": "u", "line_item_line_item_type": "Usage",
         "line_item_usage_amount": 2.0, "line_item_unblended_cost": 0.1248,
         "pricing_public_on_demand_cost": 0.1248},
        {"identity_line_item_id": "c1", "line_item_line_item_type": "SavingsPlanCoveredUsage",
         "line_item_usage_amount": 1.0, "line_item_unblended_cost": 0.0624,
         "pricing_public_on_demand_cost": 0.0624},
        {"identity_line_item_id": "c2", "line_item_line_item_type": "SavingsPlanCoveredUsage",
         "line_item_usage_amount": 0.5, "line_item_unblended_cost": 0.0312,
         "pricing_public_on_demand_cost": 0.0312},
        {"identity_line_item_id": "n", "line_item_line_item_type": "SavingsPlanNegation",
         "line_item_usage_amount": float(negation_amount), "line_item_unblended_cost": -0.0936,
         "pricing_public_on_demand_cost": None}
        | ({"identity_time_interval": "2026-12-21T00:00:00Z/2026-12-22T00:00:00Z",
            "line_item_usage_start_date": datetime(2026, 12, 21, tzinfo=UTC),
            "line_item_usage_end_date": datetime(2026, 12, 21, 1, tzinfo=UTC)} if own_row else {}),
    ])  # fmt: skip
    agg = DailyAggregator()
    agg.update(normalise(batch))
    daily = agg.finish()
    assert len(daily) == (2 if own_row else 1)
    # The invoice is unchanged: the negation still offsets the covered cost it negates.
    assert sum(r.billed_cost for r in daily) == D("0.124800")
    [got] = _planner_lines(daily)
    assert (got.quantity, got.list_usd) == (D("3.500000"), D("0.218400"))
    assert est(cache(card(*EC2_BOTH)), got, CPT).usd == D("3.5") * D("0.0542")


class _CountingPrefix:
    """``rates._REGION_PREFIX`` counting its evaluations: one per usage type read."""

    def __init__(self, inner: Any) -> None:
        self.inner, self.n = inner, 0

    def sub(self, *args: Any, **kw: Any) -> Any:
        self.n += 1
        return self.inner.sub(*args, **kw)


def _big_cache(types: int) -> tuple[planner.Cache, list[planner.Line], int]:
    """Probe P5's shape: ``types`` EC2 instance types x the fixture's products, in Lagos, Cape
    Town and Ireland, every ref fetched in full; one Windows line per type in Lagos."""
    base = [r for r in card(*EC2_BOTH).rows if "BoxUsage" in r.attrs["usagetype"]]
    rows = []
    for i in range(types):
        for r in base:
            for region in (r.region, EU) if r.region == CPT else (r.region,):
                usage = r.attrs["usagetype"].replace("t3.medium", f"x{i}.large")
                if region == EU:
                    usage = usage.replace("AFS1", "EU")
                rows.append(replace(r, region=region, sku=f"{r.sku}{i}{region}",
                                    attrs={**r.attrs, "usagetype": usage}))  # fmt: skip
    c = RateCard(rows, [], TODAY)
    lines = [line(f"LOS1-BoxUsage:x{i}.large", LOS, "100", "8.08") for i in range(types)]
    return cache(c), lines, len(rows)


def test_6a_2_the_planner_reads_each_cached_row_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # Review #227 round 2 S4 (probe P5: 21.6 s for 50 lines over 10,200 rows): the cache is
    # indexed by (service, Region, usage type) once per comparison, so the usage types read are
    # O(lines + rows), never lines x rows. Counted, not timed (defect shape 19).
    from cloudoptics.costmap.options import rates

    for types in (20, 40):
        big, lines, n_rows = _big_cache(types)
        counter = _CountingPrefix(rates._REGION_PREFIX)
        monkeypatch.setattr(rates, "_REGION_PREFIX", counter)
        got = planner.compare(lines, big)
        monkeypatch.setattr(rates, "_REGION_PREFIX", counter.inner)
        plans = {p.location: p for p in got.plans}
        assert plans[CPT].priced == len(lines) == plans[EU].priced
        assert plans[CPT].estimated_usd == len(lines) * D("7.26")
        assert counter.n <= n_rows + 25 * len(lines), (types, counter.n, n_rows)


# --- The planner through the API: shared cache, the reader's currency --------------------------


async def fetch_from_fixture(ref: PriceRef, region: str) -> list[str]:
    """``GetProducts`` as documented: TERM_MATCH and CONTAINS filters, then ``regionCode``."""
    out = []
    for d in DOCS:
        attrs = {k.lower(): str(v).lower() for k, v in d["product"]["attributes"].items()}
        ok = True
        for f in price_source.api_filters(ref, region):
            have = attrs.get(f["Field"].lower())
            want = f["Value"].lower()
            hit = have is not None and (want in have if f["Type"] == "CONTAINS" else have == want)
            ok = ok and hit
        if ok:
            out.append(json.dumps(d))
    return out


def _reset_prices(owner_sql: Any) -> None:
    owner_sql("TRUNCATE aws_price_rate, aws_price_miss, aws_price_listed, aws_price_attempt")


async def _fetch(refs: list[tuple[PriceRef, str]]) -> price_source.RefreshResult:
    from cloudoptics.platform.db import get_sessionmaker

    async with get_sessionmaker()() as db:
        return await price_source.refresh_prices(db, refs, fetch=fetch_from_fixture, now=FETCHED)


async def _load(regions: list[str]) -> planner.Cache:
    from cloudoptics.platform.db import get_sessionmaker

    async with get_sessionmaker()() as db:
        c = await price_source.load_rate_card(db, regions, TODAY)
        misses = await price_source.load_misses(db, regions)
        listed = await price_source.load_listed(db, regions)
    return planner.Cache(c, misses, listed)


async def test_6a_2_the_cache_remembers_which_refs_it_fetched_and_under_which_version(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    _reset_prices(owner_sql)
    # S5b's narrow EC2 ref (ec2_on_demand.yaml) for Cape Town; the planner's own for Lagos.
    narrow = PriceRef(service="AmazonEC2", filters={
        "instanceType": "t3.medium", "operatingSystem": "Linux", "tenancy": "Shared",
        "preInstalledSw": "NA", "capacitystatus": "Used",
    })  # fmt: skip
    t3 = planner.ref_for("AmazonEC2", "BoxUsage:t3.medium")
    done = await _fetch([(narrow, CPT), (t3, LOS)])
    assert sorted(done.ok) == [("AmazonEC2", CPT), ("AmazonEC2", LOS)]
    version = "20261224172308"
    assert sorted(owner_sql("SELECT region, filters_key, version FROM aws_price_listed")) == [
        (CPT, json.dumps(narrow.filters, sort_keys=True), version),
        (LOS, json.dumps(t3.filters, sort_keys=True), version),
    ]
    # Cape Town holds Linux only: the Windows line is "not fetched yet", never priced as Linux.
    wanted: set[tuple[str, str, str]] = set()
    assert est(await _load([CPT, LOS]), WINDOWS_LAGOS, CPT, wanted).reason == "not_cached"
    assert wanted == {("AmazonEC2", "BoxUsage:t3.medium", CPT)}
    # The location job fetches Cape Town's t3.medium in full: like with like.
    await _fetch([(t3, CPT)])
    assert est(await _load([CPT, LOS]), WINDOWS_LAGOS, CPT).usd == D("7.26")


async def test_6a_2_planner_in_the_readers_currency_rounded_once(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, location_on, clock
) -> None:
    _reset_prices(owner_sql)
    tenant, headers, connection = await workspace(client, login, owner_sql)
    day = date(2026, 12, 20)
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonEC2", LOS,
          "LOS1-BoxUsage:t3.medium", "44.928", qty="720", listed="44.928")  # fmt: skip
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonEC2", LOS,
          "LOS1-EBS:VolumeUsage.gp2", "19.70", qty="100", listed="19.70")  # fmt: skip
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonS3", CPT,
          "AFS1-TimedStorage-ByteHrs", "1633.44", qty="60000", listed="1633.44")  # fmt: skip
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonMemoryDB", EU,
          "EU-NodeUsage:db.r6g.large", "300", qty="720", listed="300")  # fmt: skip
    refs = [
        (planner.ref_for("AmazonEC2", u), r)
        for u in ("BoxUsage:t3.medium", "EBS:VolumeUsage.gp2")
        for r in (LOS, CPT)
    ] + [(planner.ref_for("AmazonS3", "TimedStorage-ByteHrs"), r) for r in (CPT, EU)]
    done = await _fetch(refs)
    assert len(done.ok) == 4
    rate = "1537.125"
    add_rates(owner_sql, [("NGN", TODAY, "official", rate, "manual")])
    r = await client.patch("/v1/me", json={"currency": "NGN"}, headers=headers)
    assert r.status_code == 200, r.text

    r = await client.get(f"/v1/tenants/{tenant}/location/planner", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["notice"] == routes.NOTICE
    assert [x["place"]["code"] for x in body["locations"]] == [CPT, LOS, EU]
    assert "latency" in body["basis"]
    # Inline jobs in tests queue nothing, and the page says so (review #227 round 2 N3).
    assert body["prices"] == {"status": "not_asked", "text": jobs.ASK_TEXT["not_asked"]}
    cpt, los, eu = body["locations"]
    # The zone's parent Region by name; each "why" with its dated sources (round 2 S3, N7).
    assert (los["place"]["parent"], los["place"]["parentName"]) == (CPT, "Africa (Cape Town)")
    assert (cpt["place"]["parent"], cpt["place"]["parentName"]) == (None, None)
    for loc in (cpt, los, eu):
        code = loc["place"]["code"]
        assert loc["why"] == catalog.WHY[code].text
        assert loc["whySources"] == [
            {"title": s.title, "url": s.url, "readOn": s.read_on.isoformat()}
            for s in catalog.WHY[code].sources
        ]

    def ngn(usd: Decimal) -> str:
        return decimal_text(round_money(usd * D(rate), "NGN"))

    now_usd = D("44.928") + D("19.70") + D("1633.44")
    est_usd = D("39.024") + D("13.09") + D("1633.44")
    assert cpt["now"]["amount"] == ngn(now_usd) and cpt["now"]["currency"] == "NGN"
    assert cpt["estimated"]["amount"] == ngn(est_usd)
    # Each figure is rounded once, and the difference is the shown figures' own: Now - There
    # always adds up on the card.
    for loc in (cpt, los, eu):
        shown = D(loc["estimated"]["amount"]) - D(loc["now"]["amount"])
        assert loc["difference"]["amount"] == decimal_text(shown), loc["place"]["code"]
    assert cpt["pricedLines"] == 3 and cpt["couldntPrice"] == {
        "amount": cpt["couldntPrice"]["amount"], "lines": 1, "unlistedLines": 0,
    }  # fmt: skip
    assert cpt["couldntPrice"]["amount"]["amount"] == ngn(D("300"))
    # Lagos: its own lines at the bill's price, S3 in Cape Town (and says so); MemoryDB not
    # offered.
    assert los["difference"]["amount"] == "0.00" and los["couldntPrice"]["lines"] == 1
    assert [(x["place"]["code"], x["lines"]) for x in los["elsewhere"]] == [(CPT, 1)]
    assert cpt["elsewhere"] == [] and eu["elsewhere"] == []
    # Europe: EC2 prices not cached (asked for in queue mode); S3 and MemoryDB priced.
    assert (eu["pricedLines"], eu["couldntPrice"]["lines"]) == (2, 2)
    assert eu["couldntPrice"]["amount"]["amount"] == ngn(D("44.928") + D("19.70"))
    services = {s["family"]: [c["status"] for c in s["cells"]] for s in body["services"]}
    assert services == {
        "ec2": ["here", "here", "here"],
        "ebs": ["here", "here", "here"],
        "memorydb": ["no", "no", "here"],
        "s3": ["here", "parent", "here"],
    }
    by_usage = {x["usageType"]: x for x in body["lines"]}
    [_, lagos_est, eu_est] = by_usage["LOS1-BoxUsage:t3.medium"]["estimates"]
    assert lagos_est["pricedIn"] == LOS and lagos_est["reason"] is None
    assert eu_est["amount"] is None and eu_est["reason"] == planner.REASON_TEXT["not_cached"]
    # Quantities in their Price List unit, without the database's trailing zeros (N7).
    assert [(by_usage[u]["quantity"], by_usage[u]["unit"]) for u in sorted(by_usage)] == [
        ("60000", "GB-Mo"), ("720", None), ("720", "Hrs"), ("100", "GB-Mo"),
    ]  # fmt: skip
    assert (body["notCompared"], body["noRegion"]) == (
        {"amount": None, "lines": 0, "unlistedLines": 0},
        {"amount": None, "lines": 0, "unlistedLines": 0},
    )
    _capture("location.planner.json", body)

    # Every line priced: "couldn't price" is no figure, never a zero.
    owner_sql("DELETE FROM cost_daily WHERE tenant_id = %s AND service_code = %s",
              tenant, "AmazonMemoryDB")  # fmt: skip
    r = await client.get(f"/v1/tenants/{tenant}/location/planner", headers=headers)
    cpt = r.json()["locations"][0]
    assert cpt["couldntPrice"] == {"amount": None, "lines": 0, "unlistedLines": 0}
    assert cpt["estimated"]["amount"] == ngn(est_usd)


async def test_6a_2_api_couldnt_price_without_list_costs_is_no_figure(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, location_on, clock
) -> None:
    _reset_prices(owner_sql)
    tenant, headers, connection = await workspace(client, login, owner_sql)
    day = date(2026, 12, 20)
    # Older exports carry no list cost: one Cape Town EC2 line, one Route 53 (no Region) line.
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonEC2", CPT,
          "AFS1-BoxUsage:t3.medium", "39.02", qty="720")  # fmt: skip
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonRoute53", None, "HostedZone",
          "0.50", qty="1")  # fmt: skip
    body = (await client.get(f"/v1/tenants/{tenant}/location/planner", headers=headers)).json()
    for loc in body["locations"]:
        assert loc["couldntPrice"] == {"amount": None, "lines": 1, "unlistedLines": 1}
        assert (loc["now"], loc["estimated"], loc["difference"]) == (None, None, None)
    assert body["noRegion"] == {"amount": None, "lines": 1, "unlistedLines": 1}
    # Partly missing: still no figure, and the count says why.
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonRoute53", None, "Queries",
          "0.40", qty="1000000", listed="0.40")  # fmt: skip
    body = (await client.get(f"/v1/tenants/{tenant}/location/planner", headers=headers)).json()
    assert body["noRegion"] == {"amount": None, "lines": 2, "unlistedLines": 1}


# --- location.prices: the missing prices, fetched by the worker ----------------------------------


def test_6a_2_refs_are_checked_before_any_fetch() -> None:
    raw = [
        ("AmazonEC2", "BoxUsage:t3.medium", CPT),
        ("AmazonEC2", "BoxUsage:t3.medium", CPT),
        ("Amazon EC2;", "BoxUsage:t3.medium", CPT),
        ("AmazonEC2", "Box'; DROP", CPT),
        ("AmazonEC2", "BoxUsage:t3.medium", "mars-north-1"),
        ("AmazonEC2", "BoxUsage:t3.medium"),
    ]
    assert jobs.valid_refs(raw) == [("AmazonEC2", "BoxUsage:t3.medium", CPT)]
    many = [("AmazonEC2", f"BoxUsage:x{i}", CPT) for i in range(jobs.MAX_REFS + 5)]
    assert len(jobs.valid_refs(many)) == jobs.MAX_REFS


async def test_6a_2_prices_job_fetches_and_remembers_what_aws_lists_none_for(  # type: ignore[no-untyped-def]
    app, owner_sql, monkeypatch
) -> None:
    _reset_prices(owner_sql)
    asked: list[tuple[str, str]] = []

    async def fetch(ref: PriceRef, region: str) -> list[str]:
        asked.append((ref.filters["usagetype__bare"], region))
        return await fetch_from_fixture(ref, region)

    raw = [("AmazonEC2", "BoxUsage:t3.medium", CPT), ("AmazonEC2", "BoxUsage:z9.huge", CPT)]
    # Off: nothing fetched.
    assert await jobs.prices_run(raw, fetch=fetch, now=FETCHED) == 0 and asked == []
    monkeypatch.setattr(get_settings(), "data_location", True)
    assert await jobs.prices_run(raw, fetch=fetch, now=FETCHED) == 1
    assert sorted(asked) == [("BoxUsage:t3.medium", CPT), ("BoxUsage:z9.huge", CPT)]
    assert owner_sql("SELECT count(DISTINCT sku) FROM aws_price_rate")[0][0] == 11
    misses = owner_sql("SELECT service, region, filters_key, reason FROM aws_price_miss")
    assert misses == [
        ("AmazonEC2", CPT, json.dumps({"usagetype__bare": "BoxUsage:z9.huge"}), "no_product")
    ]
    # Fetched in full, so the planner may take Cape Town's t3.medium products for all of them.
    assert owner_sql("SELECT service, region, filters_key, version FROM aws_price_listed") == [
        ("AmazonEC2", CPT, json.dumps({"usagetype__bare": "BoxUsage:t3.medium"}), "20261224172308")
    ]

    async def broken(ref: PriceRef, region: str) -> list[str]:
        raise RuntimeError("not for the logs")

    assert await jobs.prices_run([("AmazonS3", "Requests-Tier1", EU)], fetch=broken) == 0


def _queue(monkeypatch: pytest.MonkeyPatch, answer: bool | Exception = True) -> list[Any]:
    """Queue mode with ``defer_once`` faked: it records the job and answers ``answer`` (True:
    queued, False: one already waits), or raises it."""
    from cloudoptics.platform import jobs as platform_jobs

    queued: list[Any] = []

    async def defer_once(app: Any, name: str, lock: str, **kwargs: str) -> bool:
        if isinstance(answer, Exception):
            raise answer
        queued.append((name, lock, kwargs))
        return answer

    monkeypatch.setattr(platform_jobs, "defer_once", defer_once)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    return queued


async def test_6a_2_prices_are_asked_for_only_in_queue_mode_while_on(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    queued = _queue(monkeypatch)
    wanted = {("AmazonEC2", "BoxUsage:t3.medium", EU)}
    # Off, in queue mode (review #227 round 2 N2: the setting is what stops it, not the mode).
    assert await jobs.defer_prices(wanted) == "not_asked" and queued == []
    monkeypatch.setattr(get_settings(), "data_location", True)
    monkeypatch.setattr(get_settings(), "jobs_mode", "inline")
    assert await jobs.defer_prices(wanted) == "not_asked"
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    assert await jobs.defer_prices(set()) == "none"
    # Refs that fail the checks never reach the queue: nothing was asked for (N3).
    assert await jobs.defer_prices({("AmazonEC2", "BoxUsage:t3.medium", "mars-1")}) == "not_asked"
    assert queued == []
    assert await jobs.defer_prices(wanted) == "asked"
    assert queued == [
        (jobs.PRICES_TASK, "location.prices", {"refs": json.dumps([list(next(iter(wanted)))])})
    ]


async def test_6a_2_prices_says_what_the_queue_did(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # Review #227 round 2 N3: defer_once's own outcome. A job already waiting (its queueing
    # lock) is "waiting", never "we've asked" for a job that was dropped.
    from cloudoptics.platform import jobs as platform_jobs

    monkeypatch.setattr(get_settings(), "data_location", True)
    _queue(monkeypatch, answer=False)
    wanted = {("AmazonEC2", "BoxUsage:t3.medium", EU)}
    assert await jobs.defer_prices(wanted) == "waiting"
    assert all(jobs.ASK_TEXT[k] for k in ("asked", "waiting", "cooling_down", "not_asked"))
    assert jobs.ASK_TEXT["none"] is None
    assert "asked for them" not in jobs.ASK_TEXT["waiting"]
    # The platform's defer_once says whether it queued (a job with that queueing lock waiting:
    # False), so callers can word what happened.
    import inspect

    assert inspect.signature(platform_jobs.defer_once).return_annotation in (bool, "bool")


async def test_6a_2_defer_once_says_whether_it_queued(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    # The real queue: a second job with the same queueing lock while the first waits ("allows a
    # single job in todo status", Procrastinate queueing locks) is folded in, and says so.
    import uuid

    from cloudoptics.platform import jobs as platform_jobs

    job_app = platform_jobs.get_job_app()
    lock = f"location-r2:{uuid.uuid4()}"
    task = "platform:jobs.recover_stalled"
    try:
        first = await platform_jobs.defer_once(job_app, task, lock, timestamp="0")
        again = await platform_jobs.defer_once(job_app, task, lock, timestamp="0")
        rows = owner_sql("SELECT count(*) FROM procrastinate_jobs WHERE queueing_lock = %s", lock)
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE queueing_lock = %s", lock)
    assert (first, again, rows) == (True, False, [(1,)])


async def test_6a_2_a_busy_job_queue_is_never_a_503_on_the_planner(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, location_on, clock, monkeypatch
) -> None:
    # Review #227 round 2 N4: the job queue's pool (size 1, ADR-029 §7) busy is a 200 that says
    # the prices weren't asked for this time.
    from cloudoptics.platform.jobs import JobQueueBusyError

    _reset_prices(owner_sql)
    tenant, headers, connection = await workspace(client, login, owner_sql)
    _cost(owner_sql, tenant, connection, date(2026, 12, 20), ACCOUNT, "AmazonEC2", LOS,
          "LOS1-BoxUsage:t3.medium", "44.928", qty="720", listed="44.928")  # fmt: skip
    _queue(monkeypatch, answer=JobQueueBusyError())
    r = await client.get(f"/v1/tenants/{tenant}/location/planner", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["prices"] == {"status": "not_asked", "text": jobs.ASK_TEXT["not_asked"]}
    assert "weren't asked for this time" in jobs.ASK_TEXT["not_asked"]


async def test_6a_2_the_reader_sets_no_date_and_only_missing_prices_are_asked_for(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, location_on, clock, monkeypatch
) -> None:
    # Review #227 round 2 S1, probe P6: ``?today=2030-01-01`` made fresh prices "stale" and
    # queued them again. The planner takes no date from the reader: staleness and queueing go
    # by the server's clock, so only the truly missing ref (Ireland's t3.medium) is asked for.
    import inspect

    assert "today" not in inspect.signature(routes.region_planner).parameters
    _reset_prices(owner_sql)
    tenant, headers, connection = await workspace(client, login, owner_sql)
    _cost(owner_sql, tenant, connection, date(2026, 12, 20), ACCOUNT, "AmazonEC2", LOS,
          "LOS1-BoxUsage:t3.medium", "44.928", qty="720", listed="44.928")  # fmt: skip
    t3 = planner.ref_for("AmazonEC2", "BoxUsage:t3.medium")
    await _fetch([(t3, LOS), (t3, CPT)])
    queued = _queue(monkeypatch)
    for query in ("", "?today=2030-01-01"):
        queued.clear()
        body = (await client.get(f"/v1/tenants/{tenant}/location/planner{query}",
                                 headers=headers)).json()  # fmt: skip
        cpt = body["lines"][0]["estimates"][0]
        assert (cpt["amount"]["amount"], cpt["reason"]) == ("39.02", None), query
        assert [json.loads(k["refs"]) for _, _, k in queued] == [
            [["AmazonEC2", "BoxUsage:t3.medium", EU]]
        ], query
        assert body["prices"] == {"status": "asked", "text": jobs.ASK_TEXT["asked"]}
    # The server's clock, 40 days on: the cached prices are stale, and asked for again.
    clock[0] = NOW + timedelta(days=40)
    queued.clear()
    body = (await client.get(f"/v1/tenants/{tenant}/location/planner", headers=headers)).json()
    assert body["lines"][0]["estimates"][0]["reason"] == planner.REASON_TEXT["stale"]
    assert len(json.loads(queued[0][2]["refs"])) == 3


async def test_6a_2_the_comparison_runs_after_the_connection_is_given_back(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, location_on, clock, monkeypatch
) -> None:
    # Review #227 round 2 S4: the comparison is CPU work. It runs once the request has given its
    # database connection back (``db.release``), in a worker thread, not on the event loop.
    import threading

    from cloudoptics.platform.db import get_engine

    tenant, headers, connection = await workspace(client, login, owner_sql)
    _cost(owner_sql, tenant, connection, date(2026, 12, 20), ACCOUNT, "AmazonEC2", LOS,
          "LOS1-BoxUsage:t3.medium", "44.928", qty="720", listed="44.928")  # fmt: skip
    seen: list[tuple[int, bool]] = []
    compare = planner.compare

    def watched(*args: Any, **kw: Any) -> planner.Comparison:
        seen.append((get_engine().sync_engine.pool.checkedout(),
                     threading.current_thread() is threading.main_thread()))  # fmt: skip
        return compare(*args, **kw)

    monkeypatch.setattr(planner, "compare", watched)
    r = await client.get(f"/v1/tenants/{tenant}/location/planner", headers=headers)
    assert r.status_code == 200, r.text
    assert seen == [(0, False)]


async def test_6a_2_a_failed_fetch_is_not_asked_again_within_its_cooldown(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, location_on, clock, monkeypatch
) -> None:
    # Review #227 round 2 S1: a fetch that failed (throttled, refused, a partial or mixed
    # version, the page cap, a deadlock) is remembered per ref with its time; neither the page
    # nor the job asks for it again for ``price_source.ATTEMPT_COOLDOWN``.
    from botocore.exceptions import ClientError

    _reset_prices(owner_sql)
    tenant, headers, connection = await workspace(client, login, owner_sql)
    _cost(owner_sql, tenant, connection, date(2026, 12, 20), ACCOUNT, "AmazonEC2", LOS,
          "LOS1-BoxUsage:t3.medium", "44.928", qty="720", listed="44.928")  # fmt: skip
    t3 = planner.ref_for("AmazonEC2", "BoxUsage:t3.medium")
    await _fetch([(t3, LOS), (t3, CPT)])
    asked: list[str] = []

    async def throttled(ref: PriceRef, region: str) -> list[str]:
        asked.append(region)
        error = {"Error": {"Code": "ThrottlingException", "Message": "not for the logs"}}
        raise ClientError(error, "GetProducts")

    raw = [("AmazonEC2", "BoxUsage:t3.medium", EU)]
    assert await jobs.prices_run(raw, fetch=throttled, now=NOW) == 0 and asked == [EU]
    key = json.dumps({"usagetype__bare": "BoxUsage:t3.medium"})
    assert owner_sql("SELECT service, region, filters_key, outcome FROM aws_price_attempt") == [
        ("AmazonEC2", EU, key, "ThrottlingException")
    ]
    # The job itself skips it inside the cooldown (a second job queued meanwhile asks nothing).
    assert await jobs.prices_run(raw, fetch=throttled, now=NOW + timedelta(minutes=59)) == 0
    assert asked == [EU]
    # The page doesn't queue it either, and says why.
    queued = _queue(monkeypatch)
    body = (await client.get(f"/v1/tenants/{tenant}/location/planner", headers=headers)).json()
    assert queued == [] and body["prices"]["status"] == "cooling_down"
    # An hour on, it is asked for again.
    clock[0] = NOW + price_source.ATTEMPT_COOLDOWN + timedelta(seconds=1)
    body = (await client.get(f"/v1/tenants/{tenant}/location/planner", headers=headers)).json()
    assert body["prices"]["status"] == "asked" and len(queued) == 1
    # A failure outside the fetch (a deadlock, a lost connection) is remembered the same way,
    # by its type only.
    _reset_prices(owner_sql)

    async def deadlocked(ref: PriceRef, region: str) -> list[str]:
        raise RuntimeError("not for the logs")

    assert await jobs.prices_run(raw, fetch=deadlocked, now=NOW) == 0
    assert owner_sql("SELECT outcome FROM aws_price_attempt") == [("RuntimeError",)]


async def test_6a_2_a_fetch_stopped_at_its_deadline_still_starts_the_cooldown(  # type: ignore[no-untyped-def]
    app, owner_sql, location_on
) -> None:
    # Review #239 N1: the job's deadline (``platform.jobs.deadline_middleware``, 15 minutes)
    # cancels the fetch with CancelledError, which ``except Exception`` never catches. The ask
    # is still remembered ("cancelled"), so the next ask waits out the cooldown instead of
    # repeating the same long fetch; the cancellation itself goes on.
    import asyncio

    _reset_prices(owner_sql)
    started = asyncio.Event()

    async def slow(ref: PriceRef, region: str) -> list[str]:
        started.set()
        await asyncio.sleep(3600)
        return []

    raw = [("AmazonEC2", "BoxUsage:t3.medium", EU)]
    job = asyncio.create_task(jobs.prices_run(raw, fetch=slow, now=NOW))
    await asyncio.wait_for(started.wait(), timeout=30)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    key = json.dumps({"usagetype__bare": "BoxUsage:t3.medium"})
    assert owner_sql("SELECT service, region, filters_key, outcome FROM aws_price_attempt") == [
        ("AmazonEC2", EU, key, "cancelled")
    ]
    asked: list[str] = []

    async def fetch(ref: PriceRef, region: str) -> list[str]:
        asked.append(region)
        return []

    assert await jobs.prices_run(raw, fetch=fetch, now=NOW + timedelta(minutes=59)) == 0
    assert asked == []


def test_6a_2_prices_task_registered(app) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.platform import jobs as platform_jobs

    tasks = platform_jobs.get_job_app().tasks
    [task] = [t for n, t in tasks.items() if n.endswith("location.prices")]
    assert task.queue == "costmap"
    assert jobs.PRICES_TASK in platform_jobs.TASK_TIMEOUTS
