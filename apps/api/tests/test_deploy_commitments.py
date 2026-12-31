"""Held commitments with the utilisation check (plan Task 17, ADR-024 §4.6; S40, S44, "no up to").

Every amount here is made up for the test; none is an AWS price."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from cloudoptics.costmap.deploy import commitments as cm
from cloudoptics.costmap.deploy.commitments import (
    Day,
    Effective,
    carries_over,
    confidence_cap,
    effective_cost,
    held_from_rows,
    lost,
    present_effective,
)
from cloudoptics.costmap.deploy.types import Held

TODAY = date(2026, 12, 22)
ENDS = datetime(2027, 1, 21, tzinfo=UTC)  # 30 days after TODAY
D = Decimal


@dataclass
class Row:
    kind: str
    commitment_id: str
    plan_type: str | None = None
    hourly_commitment_usd: Decimal | None = Decimal(1)
    ends_at: datetime | None = ENDS
    region_id: str | None = "us-east-1"
    details: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    upfront_usd: Decimal | None = None
    term_months: int | None = 12


def held(
    kind: str,
    family: str | None = None,
    region: str | None = "us-east-1",
    engine: str | None = None,
    licence: str | None = None,
) -> Held:
    return Held("c1", kind, D("1"), ENDS, family, region, engine, licence)  # type: ignore[arg-type]


# --- rows -> Held ------------------------------------------------------------------------------


def test_held_from_rows_kinds_and_families() -> None:
    rows = [
        Row("savings_plan", "sp-c", "Compute", region_id=None, description="Compute Savings Plan"),
        Row(
            "savings_plan",
            "sp-e",
            "EC2Instance",
            description="EC2Instance Savings Plan m5 us-east-1",
        ),
        Row(
            "ec2_reserved",
            "ri-1",
            "standard",
            D("0.05"),
            details={"instanceType": "m5.large", "scope": "Region"},
            description="2 x m5.large Linux/UNIX",
            upfront_usd=D("876"),
        ),
        Row(
            "ec2_reserved",
            "ri-z",
            "standard",
            details={"instanceType": "c4.xlarge", "scope": "Availability Zone"},
            description="1 x c4.xlarge Linux/UNIX",
        ),
        Row(
            "ec2_reserved",
            "ri-w",
            "standard",
            details={"instanceType": "m5.large", "scope": "Region"},
            description="1 x m5.large Windows",
        ),
        Row(
            "rds_reserved",
            "rds-1",
            details={"instanceClass": "db.r6g.large"},
            description="1 x db.r6g.large postgresql",
        ),
        Row("savings_plan", "sp-x", "SageMaker"),  # not a compute commitment
        Row("ec2_reserved", "ri-old", ends_at=None),
    ]
    got = {h.commitment_id: h for h in held_from_rows(rows)}
    assert set(got) == {"sp-c", "sp-e", "ri-1", "ri-z", "ri-w", "rds-1"}
    assert got["sp-c"].kind == "compute_sp" and got["sp-c"].family is None
    assert got["sp-e"].kind == "ec2_instance_sp" and got["sp-e"].family == "m5"
    # A regional Linux RI is size-flexible: its family; zonal and Windows RIs are not: the type.
    assert got["ri-1"].kind == "ec2_ri" and got["ri-1"].family == "m5"
    assert got["ri-z"].family == "c4.xlarge"
    assert got["ri-w"].family == "m5.large"
    assert got["rds-1"].kind == "rds_ri" and got["rds-1"].family == "db.r6g"
    # An RI's hourly cost includes its upfront fee spread over the term (a Savings Plan's
    # commitment already is the whole hourly amount): 0.05 + 876 / (12 x 730) = 0.15.
    assert got["ri-1"].hourly_usd == D("0.150000")
    assert got["sp-c"].hourly_usd == D("1")


def test_held_ends_in_utc_whatever_zone_the_row_was_read_in() -> None:
    """The database hands ``ends_at`` over in its session's zone, and every reader of a Held
    takes ``ends_at.date()`` as a UTC day: live (``effective_cost``), the stranded days, plan,
    replatform, tune's "ends on" and the report pack. Read 14 hours ahead of UTC or 10 behind,
    the end is the same UTC instant and the same UTC day."""
    late = datetime(2027, 1, 20, 23, 30, tzinfo=UTC)
    early = datetime(2027, 1, 21, 0, 30, tzinfo=UTC)
    ahead, behind = timezone(timedelta(hours=14)), timezone(timedelta(hours=-10))
    rows = [
        Row("savings_plan", "ahead", "Compute", ends_at=late.astimezone(ahead)),
        Row("savings_plan", "behind", "Compute", ends_at=early.astimezone(behind)),
    ]
    got = {h.commitment_id: h.ends_at for h in held_from_rows(rows)}
    assert got == {"ahead": late, "behind": early}
    assert {k: (v.utcoffset(), v.date()) for k, v in got.items()} == {
        "ahead": (timedelta(0), date(2027, 1, 20)),
        "behind": (timedelta(0), date(2027, 1, 21)),
    }


def test_portability_table() -> None:
    """Every row of §4.6, both ways."""
    csp = held("compute_sp", region=None)
    for option in (
        "ec2_on_demand",
        "ecs_ec2",
        "eks_ec2_nodes",
        "ecs_fargate",
        "ecs_express_mode",
        "lambda_event",
        "lambda_function_url",
        "ecs_managed_instances",
        "lambda_managed_instances",
    ):
        assert carries_over(csp, option, "on_demand", "m5.large", "eu-west-1"), option
    for option in ("app_runner", "rds_instance", "aurora_serverless", "dynamodb_on_demand"):
        assert not carries_over(csp, option, "on_demand", None, "us-east-1"), option
    assert not carries_over(csp, "ec2_on_demand", "spot", "m5.large", "us-east-1")

    esp = held("ec2_instance_sp", family="m5")
    assert carries_over(esp, "ec2_on_demand", "on_demand", "m5.2xlarge", "us-east-1")
    assert carries_over(esp, "ecs_ec2", "on_demand", "m5.large", "us-east-1")
    assert not carries_over(esp, "ec2_on_demand", "on_demand", "m6g.large", "us-east-1")
    assert not carries_over(esp, "ec2_on_demand", "on_demand", "m5.large", "eu-west-1")
    for option in ("ecs_fargate", "lambda_event", "ecs_managed_instances"):
        assert not carries_over(esp, option, "on_demand", "m5.large", "us-east-1"), option

    ri = held("ec2_ri", family="m5")
    assert carries_over(ri, "ec2_on_demand", "on_demand", "m5.xlarge", "us-east-1")  # DC22
    assert not carries_over(ri, "ec2_on_demand", "on_demand", "m5a.xlarge", "us-east-1")
    assert not carries_over(ri, "ecs_fargate", "on_demand", None, "us-east-1")
    exact = held("ec2_ri", family="c4.xlarge")  # zonal or not size-flexible
    assert carries_over(exact, "ec2_on_demand", "on_demand", "c4.xlarge", "us-east-1")
    assert not carries_over(exact, "ec2_on_demand", "on_demand", "c4.large", "us-east-1")

    rds = held("rds_ri", family="db.r6g", engine="postgresql")
    pg = {"engine": "postgresql"}
    assert carries_over(rds, "rds_instance", "on_demand", "db.r6g.xlarge", "us-east-1", **pg)
    assert not carries_over(rds, "rds_instance", "on_demand", "db.r7g.large", "us-east-1", **pg)
    assert not carries_over(rds, "aurora_serverless", "on_demand", None, "us-east-1")  # DC22
    assert not carries_over(rds, "ec2_on_demand", "on_demand", "r6g.large", "us-east-1")


# --- the utilisation check ----------------------------------------------------------------------


def day(
    freed: str, absorb: str = "0", elsewhere: str = "0", cid: str = "c1", on: date = TODAY
) -> Day:
    return Day(D(freed), D(absorb), D(elsewhere), cid, on)


def month(freed: str, absorb: str = "0", elsewhere: str = "0", cid: str = "c1") -> list[Day]:
    """The same figures on each of the last 30 days."""
    return [day(freed, absorb, elsewhere, cid, TODAY - timedelta(days=i)) for i in range(30)]


def test_lost_is_never_negative() -> None:
    assert lost(day("24", "10", "4")) == D("10")
    assert lost(day("24", "30", "0")) == D("0")


def test_unused_savings_plan_share_counted() -> None:
    """A cheaper alternative leaves part of a $1/h plan unused with no other usage: lost > 0."""
    h = (held("compute_sp", region=None),)
    days = month("24", "10", "0")
    got = effective_cost(
        D("1000"), D("900"), D("0"), h, days, TODAY, D("0.5"), carried=frozenset({"c1"})
    )
    assert got.lost_month_usd > 0
    dpm = D(730) / D(24)
    assert got.lost_month_usd == (D("14") * dpm).quantize(D("0.000001"))
    # Covered: 10 commitment dollars a day of eligible usage at the plan's rate (20 at list).
    covered = D("10") * dpm
    want = D("1000") - covered / D("0.5") + covered + D("14") * dpm
    assert got.month_usd == want.quantize(D("0.000001"))
    # Stranded: the lost share each day until the plan ends (30 days).
    assert got.stranded_usd == D("420.000000")
    assert not got.rate_estimated


def test_elsewhere_usage_absorbs_freed_commitment() -> None:
    h = (held("compute_sp", region=None),)
    days = month("24", "10", "14")
    got = effective_cost(
        D("1000"), D("900"), D("0"), h, days, TODAY, D("0.5"), carried=frozenset({"c1"})
    )
    assert got.lost_month_usd == 0 and got.stranded_usd == 0


def test_discount_never_applied_to_all_alt_usage() -> None:
    """Only eligible usage up to what the freed commitment covers gets the plan's rate."""
    h = (held("compute_sp", region=None),)
    # The caller claims the alternative absorbs more than its eligible usage allows.
    days = month("100", "100", "0")
    got = effective_cost(
        D("500"), D("60"), D("0"), h, days, TODAY, D("0.5"), carried=frozenset({"c1"})
    )
    # At most 60 of list usage is covered, at 30 commitment dollars: 500 - 60 + 30, plus the
    # freed commitment the alternative could not take up, which is lost.
    assert got.month_usd - got.lost_month_usd == D("470.000000")
    assert got.lost_month_usd == D("3011.666667")  # (100 - 30 / (730 / 24)) a day


def test_fees_never_discounted() -> None:
    """LMI and ECS Managed Instances fees are outside eligible usage; a call that puts them
    inside is refused."""
    h = (held("compute_sp", region=None),)
    days = month("50", "50", "0")
    got = effective_cost(
        D("300"), D("200"), D("100"), h, days, TODAY, D("0.5"), carried=frozenset({"c1"})
    )
    # 200 eligible covered at half: 300 - 200 + 100 = 200; the 100 fee stays at list.
    assert got.month_usd - got.lost_month_usd == D("200.000000")
    with pytest.raises(ValueError, match="fee"):
        effective_cost(
            D("300"), D("250"), D("100"), h, days, TODAY, D("0.5"), carried=frozenset({"c1"})
        )


def test_non_portable_commitment_stranded_in_full() -> None:
    h = (held("rds_ri", family="db.r6g"),)
    days = month("24", "24", "24")  # absorption and other usage are ignored (worst case)
    got = effective_cost(D("500"), D("0"), D("0"), h, days, TODAY, D("0.5"), carried=frozenset())
    dpm = D(730) / D(24)
    assert got.lost_month_usd == (D("24") * dpm).quantize(D("0.000001"))
    assert got.stranded_usd == D("720.000000")
    assert got.month_usd == (D("500") + D("24") * dpm).quantize(D("0.000001"))


def test_commitment_already_ended_strands_nothing() -> None:
    gone = Held("c1", "compute_sp", D("1"), datetime(2026, 12, 1, tzinfo=UTC), None, None)
    got = effective_cost(
        D("500"), D("0"), D("0"), (gone,), month("24"), TODAY, D("0.5"), carried=frozenset()
    )
    assert got.stranded_usd == 0 and got.lost_month_usd == 0 and got.month_usd == D("500.000000")


def test_rate_estimated_caps_confidence() -> None:
    h = (held("compute_sp", region=None),)
    days = month("24", "10", "0")
    est = effective_cost(
        D("1000"),
        D("900"),
        D("0"),
        h,
        days,
        TODAY,
        None,
        carried=frozenset({"c1"}),
        observed_share=D("0.6"),
    )
    assert est.rate_estimated and confidence_cap(est) == "medium"
    known = effective_cost(
        D("1000"), D("900"), D("0"), h, days, TODAY, D("0.6"), carried=frozenset({"c1"})
    )
    assert not known.rate_estimated and confidence_cap(known) is None
    assert est.month_usd == known.month_usd
    with pytest.raises(ValueError):  # no rate at all is refused, never a made-up discount
        effective_cost(D("500"), D("400"), D("0"), h, days, TODAY, None, carried=frozenset({"c1"}))
    # Nothing held: nothing estimated.
    none = effective_cost(D("500"), D("400"), D("0"), (), [], TODAY, None, carried=frozenset())
    assert none == Effective(D("500.000000"), D("0"), D("0"), False)


def test_present_effective_is_the_bill() -> None:
    assert present_effective(D("123.4567891")) == D("123.456789")


def test_no_up_to_figures() -> None:
    """No percentage constant in the module, and nothing it returns is a percentage."""
    source = Path(cm.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                assert "%" not in node.value and "up to" not in node.value.lower()
            elif isinstance(node.value, int | float) and not isinstance(node.value, bool):
                assert not 0 < node.value < 1, node.value
                assert node.value not in (100, 72), node.value
    assert 'Decimal("0.' not in source
    assert {f for f in Effective.__dataclass_fields__} == {
        "month_usd",
        "lost_month_usd",
        "stranded_usd",
        "rate_estimated",
    }


def test_elsewhere_usage_shared_across_commitments() -> None:
    """#173 review I1: other usage can take up the freed commitment once. Two Compute Savings
    Plans each free $10 a day and the account has $10 a day of other eligible usage: $10 a day is
    lost, not $0."""
    a = Held("sp-a", "compute_sp", D("1"), ENDS, None, None)
    b = Held("sp-b", "compute_sp", D("1"), ENDS, None, None)
    days = month("10", "0", "10", "sp-a") + month("10", "0", "10", "sp-b")
    got = effective_cost(
        D("100"), D("0"), D("0"), (a, b), days, TODAY, D("0.5"), carried=frozenset({"sp-a", "sp-b"})
    )
    dpm = D(730) / D(24)
    assert got.lost_month_usd == (D("10") * dpm).quantize(D("0.000001"))
    assert got.stranded_usd == D("300.000000")


def test_elsewhere_pool_is_per_day() -> None:
    """Round 3 I1 (the reviewer's example): two Compute Savings Plans each free $10 on day 1 and
    $0 on day 2; other eligible usage is $10 on day 1 and $30 on day 2. On day 1 only $10 can
    float, so $10 is lost; day 2 frees nothing. $10 over 2 days: $5 a day, not $0."""
    a = Held("sp-a", "compute_sp", D("1"), ENDS, None, None)
    b = Held("sp-b", "compute_sp", D("1"), ENDS, None, None)
    d1, d2 = TODAY - timedelta(days=2), TODAY - timedelta(days=1)
    days = [
        day("10", "0", "10", "sp-a", d1),
        day("0", "0", "30", "sp-a", d2),
        day("10", "0", "10", "sp-b", d1),
        day("0", "0", "30", "sp-b", d2),
    ]
    got = effective_cost(
        D("100"), D("0"), D("0"), (a, b), days, TODAY, D("0.5"), carried=frozenset({"sp-a", "sp-b"})
    )
    dpm = D(730) / D(24)
    assert got.lost_month_usd == (D("5") * dpm).quantize(D("0.000001"))
    assert got.stranded_usd == D("150.000000")  # sp-b loses $5 a day for the 30 days left


def test_absorption_room_is_per_day() -> None:
    """Round 3 I1: the alternative's eligible usage is room each day, taken up once across the
    commitments that day. $10 a day of room; two plans each free $10 with $10 to absorb on day
    1 and nothing on day 2: day 1 absorbs $10 once, the other plan loses $10."""
    a = Held("sp-a", "compute_sp", D("1"), ENDS, None, None)
    b = Held("sp-b", "compute_sp", D("1"), ENDS, None, None)
    d1, d2 = TODAY - timedelta(days=2), TODAY - timedelta(days=1)
    days = [
        day("10", "10", "0", "sp-a", d1),
        day("0", "0", "0", "sp-a", d2),
        day("10", "10", "0", "sp-b", d1),
        day("0", "0", "0", "sp-b", d2),
    ]
    dpm = D(730) / D(24)
    eligible = D(20) * dpm  # $10 a day of room at a share of 0.5
    got = effective_cost(
        eligible,
        eligible,
        D("0"),
        (a, b),
        days,
        TODAY,
        D("0.5"),
        carried=frozenset({"sp-a", "sp-b"}),
    )
    assert got.lost_month_usd == (D("5") * dpm).quantize(D("0.000001"))


# --- RDS RI portability (#173 review I3) ---------------------------------------------------------
# https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_WorkingWithReservedDBInstances.html
# and .../AuroraUserGuide/USER_WorkingWithReservedDBInstances.html, read 22 Dec 2026.


def _rds_row(cid: str, description: str) -> Row:
    cls = next(w for w in description.split() if w.startswith("db."))
    return Row("rds_reserved", cid, details={"instanceClass": cls}, description=description)


def test_rds_ri_engine_and_licence_parsed_from_description() -> None:
    """``commitments/aws.py`` stores "{count} x {class} {ProductDescription}[ Multi-AZ]"."""
    rows = [
        _rds_row("pg", "1 x db.r6g.large postgresql"),
        _rds_row("ss", "2 x db.m5.large sqlserver-se(li) Multi-AZ"),
        _rds_row("ob", "1 x db.r5.large oracle-ee(byol)"),
        _rds_row("au", "1 x db.r5.large aurora"),
        _rds_row("ap", "1 x db.r6g.large aurora-postgresql"),
        _rds_row("no", "db.r6g.large"),  # not in the stored shape: no engine
    ]
    got = {h.commitment_id: h for h in held_from_rows(rows)}
    assert (got["pg"].engine, got["pg"].licence) == ("postgresql", None)
    assert (got["ss"].engine, got["ss"].licence) == ("sqlserver-se", "license-included")
    assert (got["ob"].engine, got["ob"].licence) == ("oracle-ee", "bring-your-own-license")
    assert got["au"].engine == "aurora-mysql"  # "aurora" is Aurora MySQL's legacy engine name
    assert got["ap"].engine == "aurora-postgresql"
    assert got["no"].engine is None


def test_rds_ri_engine_must_match() -> None:
    """ "DB engine (The DB engine's version number doesn't need to match.)"."""
    pg = held("rds_ri", family="db.r6g", engine="postgresql")
    assert carries_over(
        pg, "rds_instance", "on_demand", "db.r6g.large", "us-east-1", engine="postgres"
    )
    assert not carries_over(
        pg, "rds_instance", "on_demand", "db.r6g.large", "us-east-1", engine="mysql"
    )
    assert not carries_over(pg, "rds_instance", "on_demand", "db.r6g.large", "us-east-1")
    unknown = held("rds_ri", family="db.r6g", engine=None)
    assert not carries_over(
        unknown, "rds_instance", "on_demand", "db.r6g.large", "us-east-1", engine="postgresql"
    )


def test_rds_ri_sql_server_and_oracle_li_exact_class_only() -> None:
    """ "Size flexibility does not apply to RDS for SQL Server and RDS for Oracle License
    Included."; Oracle BYOL is size-flexible."""
    rows = [
        _rds_row("ss", "1 x db.m5.large sqlserver-se(li)"),
        _rds_row("ol", "1 x db.r5.large oracle-se2(li)"),
        _rds_row("ob", "1 x db.r5.large oracle-ee(byol)"),
    ]
    got = {h.commitment_id: h for h in held_from_rows(rows)}
    assert got["ss"].family == "db.m5.large" and got["ol"].family == "db.r5.large"
    assert got["ob"].family == "db.r5"
    ss = {"engine": "sqlserver-se", "licence": "license-included"}
    assert carries_over(got["ss"], "rds_instance", "on_demand", "db.m5.large", "us-east-1", **ss)
    assert not carries_over(
        got["ss"], "rds_instance", "on_demand", "db.m5.xlarge", "us-east-1", **ss
    )
    ob = {"engine": "oracle-ee", "licence": "bring-your-own-license"}
    assert carries_over(got["ob"], "rds_instance", "on_demand", "db.r5.2xlarge", "us-east-1", **ob)


def test_rds_ri_licence_must_match() -> None:
    """ "License type (license-included or bring-your-own-license)"; unknown is not a match."""
    ob = held("rds_ri", family="db.r5", engine="oracle-ee", licence="bring-your-own-license")
    li = {"engine": "oracle-ee", "licence": "license-included"}
    assert not carries_over(ob, "rds_instance", "on_demand", "db.r5.large", "us-east-1", **li)
    assert not carries_over(
        ob, "rds_instance", "on_demand", "db.r5.large", "us-east-1", engine="oracle-ee"
    )


def test_aurora_and_rds_ris_never_cross() -> None:
    """Aurora engines are their own engines ("aurora-postgresql" is not "postgresql"): an
    Aurora RI never covers RDS for PostgreSQL and an RDS RI never covers Aurora; an Aurora RI
    covers provisioned Aurora of its engine and class type, never Aurora Serverless."""
    aurora = held("rds_ri", family="db.r6g", engine="aurora-postgresql")
    rds = held("rds_ri", family="db.r6g", engine="postgresql")
    to_rds = ("rds_instance", "on_demand", "db.r6g.large", "us-east-1")
    to_aurora = ("aurora_provisioned", "on_demand", "db.r6g.large", "us-east-1")
    assert not carries_over(aurora, *to_rds, engine="postgresql")
    assert not carries_over(rds, *to_aurora, engine="aurora-postgresql")
    assert carries_over(aurora, *to_aurora, engine="aurora-postgresql")
    assert not carries_over(aurora, *to_aurora, engine="aurora-mysql")
    assert not carries_over(
        aurora, "aurora_serverless", "on_demand", None, "us-east-1", engine="aurora-postgresql"
    )
    # An Aurora engine named for an RDS option (or the reverse) is not a match either.
    assert not carries_over(aurora, *to_rds, engine="aurora-postgresql")
    assert not carries_over(rds, *to_aurora, engine="postgresql")
