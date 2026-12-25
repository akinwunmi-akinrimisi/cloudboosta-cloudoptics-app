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
        "kind": "region", "parent": None,
    }  # fmt: skip
    pay = "arn:aws:rds:eu-west-1:111122223333:db:pay"
    assert (rds["resources"], rds["resourceIds"]) == (1, [pay])
    assert (rds["firstDay"], rds["lastDay"], rds["billRows"]) == ("2026-12-20", "2026-12-20", 1)
    assert rds["usageTypes"] == ["EU-RDS:GP2-Storage"] and rds["accountId"] == ACCOUNT
    assert s3["place"] is None and s3["resources"] is None
    assert ebs["place"]["country"] == "Nigeria" and ebs["place"]["parent"] == "af-south-1"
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
    assert "enable" in catalog.WHY[CPT].lower()
    assert "opt in" in catalog.WHY[LOS].lower() and "Africa (Cape Town)" in catalog.WHY[LOS]
    assert "on by default" in catalog.WHY[EU]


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
    owner_sql("TRUNCATE aws_price_rate, aws_price_miss, aws_price_listed")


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
    client: AsyncClient, login, owner_sql, location_on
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

    r = await client.get(f"/v1/tenants/{tenant}/location/planner?today={TODAY}", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["notice"] == routes.NOTICE
    assert [x["place"]["code"] for x in body["locations"]] == [CPT, LOS, EU]
    assert "latency" in body["basis"] and body["pricesAsked"] is False  # inline jobs in tests
    cpt, los, eu = body["locations"]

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
    assert by_usage["LOS1-BoxUsage:t3.medium"]["quantity"] == "720.000000"
    assert (body["notCompared"], body["noRegion"]) == (
        {"amount": None, "lines": 0, "unlistedLines": 0},
        {"amount": None, "lines": 0, "unlistedLines": 0},
    )
    _capture("location.planner.json", body)

    # Every line priced: "couldn't price" is no figure, never a zero.
    owner_sql("DELETE FROM cost_daily WHERE tenant_id = %s AND service_code = %s",
              tenant, "AmazonMemoryDB")  # fmt: skip
    r = await client.get(f"/v1/tenants/{tenant}/location/planner?today={TODAY}", headers=headers)
    cpt = r.json()["locations"][0]
    assert cpt["couldntPrice"] == {"amount": None, "lines": 0, "unlistedLines": 0}
    assert cpt["estimated"]["amount"] == ngn(est_usd)


async def test_6a_2_api_couldnt_price_without_list_costs_is_no_figure(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, location_on
) -> None:
    _reset_prices(owner_sql)
    tenant, headers, connection = await workspace(client, login, owner_sql)
    day = date(2026, 12, 20)
    # Older exports carry no list cost: one Cape Town EC2 line, one Route 53 (no Region) line.
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonEC2", CPT,
          "AFS1-BoxUsage:t3.medium", "39.02", qty="720")  # fmt: skip
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonRoute53", None, "HostedZone",
          "0.50", qty="1")  # fmt: skip
    body = (
        await client.get(f"/v1/tenants/{tenant}/location/planner?today={TODAY}", headers=headers)
    ).json()
    for loc in body["locations"]:
        assert loc["couldntPrice"] == {"amount": None, "lines": 1, "unlistedLines": 1}
        assert (loc["now"], loc["estimated"], loc["difference"]) == (None, None, None)
    assert body["noRegion"] == {"amount": None, "lines": 1, "unlistedLines": 1}
    # Partly missing: still no figure, and the count says why.
    _cost(owner_sql, tenant, connection, day, ACCOUNT, "AmazonRoute53", None, "Queries",
          "0.40", qty="1000000", listed="0.40")  # fmt: skip
    body = (
        await client.get(f"/v1/tenants/{tenant}/location/planner?today={TODAY}", headers=headers)
    ).json()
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


async def test_6a_2_prices_are_asked_for_only_in_queue_mode_while_on(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.platform import jobs as platform_jobs

    queued: list[tuple[str, str, dict[str, str]]] = []

    async def defer_once(app: Any, name: str, lock: str, **kwargs: str) -> None:
        queued.append((name, lock, kwargs))

    monkeypatch.setattr(platform_jobs, "defer_once", defer_once)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    wanted = {("AmazonEC2", "BoxUsage:t3.medium", EU)}
    assert await jobs.defer_prices(wanted) is False  # off
    monkeypatch.setattr(get_settings(), "data_location", True)
    monkeypatch.setattr(get_settings(), "jobs_mode", "inline")
    assert await jobs.defer_prices(wanted) is False
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    assert await jobs.defer_prices(set()) is False
    assert await jobs.defer_prices(wanted) is True
    assert queued == [
        (jobs.PRICES_TASK, "location.prices", {"refs": json.dumps([list(next(iter(wanted)))])})
    ]


def test_6a_2_prices_task_registered(app) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.platform import jobs as platform_jobs

    tasks = platform_jobs.get_job_app().tasks
    [task] = [t for n, t in tasks.items() if n.endswith("location.prices")]
    assert task.queue == "costmap"
    assert jobs.PRICES_TASK in platform_jobs.TASK_TIMEOUTS
