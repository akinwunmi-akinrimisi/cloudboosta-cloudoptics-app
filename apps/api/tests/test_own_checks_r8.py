"""R8 checks the customer's purchase itself (OWN-CHECKS; defect shape 41: an offer that
vanished is not a purchase).

R8 advises a Compute Savings Plan for the payer. Before, it had no check of its own: when
the advisory stopped offering the plan (bills late, usage fell, the plan was bought), the
row was verified and credited its estimate. Now the row is verified only when a Savings Plan
that covers the usage (Compute or EC2 Instance) or an EC2 Reserved Instance, started after
the row opened, is active in the commitments Cloudoptics reads (``DescribeSavingsPlans``,
``DescribeReservedInstances``; the daily refresh). Credited in proportion to the hourly
commitment bought, at most the row's estimate. An offer gone without such a purchase
expires; without a full read of the commitments since the row opened, it cannot tell.
"""

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from test_commitments import ACCOUNT, FakeEc2, healthy_workspace, world  # noqa: F401 - fixture
from test_commitments import eligible as bill_day
from test_rule_changes import nothing_counted, outcome
from test_verification import NOW, item, verify_at

from cloudoptics.analysis.engine import run_analysis
from cloudoptics.recommendations import verification
from cloudoptics.recommendations.verification import Bought, Item

R8 = "R8_savings_plan"
OPENED = NOW - timedelta(days=3)


def r8_item(*bought: Bought, read_at: datetime | None = NOW, **kw: Any) -> Item:
    i = item(R8, missing=True, recommended={"hourlyCommitmentUsd": 0.4}, **kw)
    return replace(i, bill_only=True, opened_at=OPENED, commitments=bought,
                   commitments_read_at=read_at, estimate_usd_month=120.0)  # fmt: skip


def plan(hourly: float = 0.4, *, start: datetime = OPENED + timedelta(days=1),
         kind: str = "savings_plan", plan_type: str | None = "Compute", state: str = "active",
         upfront: float | None = 0.0, term_months: int | None = 12) -> Bought:  # fmt: skip
    return Bought(kind=kind, plan_type=plan_type, state=state, hourly_usd=hourly,
                  upfront_usd=upfront, term_months=term_months, starts_at=start)  # fmt: skip


def test_r8_a_plan_bought_after_the_row_opened_verifies_it() -> None:
    check = verification.check_for(R8)
    full = check(r8_item(plan()))
    assert (full.outcome, full.code, full.at) == ("implemented", "commitment_bought",
                                                  OPENED + timedelta(days=1))  # fmt: skip
    assert full.estimate_usd_month == pytest.approx(120.0)
    # A first step of the ladder: credited in proportion, never more than the row's estimate.
    assert check(r8_item(plan(0.1))).estimate_usd_month == pytest.approx(30.0)
    assert check(r8_item(plan(0.3), plan(0.3))).estimate_usd_month == pytest.approx(120.0)
    # An EC2 Instance Savings Plan and an EC2 Reserved Instance cover the same usage. The
    # reservation's upfront fee is spread over its term (12 months of 730 hours).
    assert check(r8_item(plan(plan_type="EC2Instance"))).code == "commitment_bought"
    ri = plan(0.05, kind="ec2_reserved", plan_type="standard", upfront=438.0)
    assert check(r8_item(ri)).estimate_usd_month == pytest.approx(120 * (0.05 + 0.05) / 0.4)


@pytest.mark.parametrize(
    "bought",
    [
        plan(start=OPENED - timedelta(days=1)),  # held before the row: not this fix
        plan(start=OPENED),
        plan(state="queued"),  # bought to start later: not covering anything yet
        plan(state="returned"),  # returned within the 7 days
        plan(plan_type="SageMaker"),  # covers other usage
        plan(kind="rds_reserved", plan_type=None),
        plan(0.0),  # no amount to credit
    ],
)
def test_r8_no_plan_that_covers_the_usage_is_not_a_fix(bought: Bought) -> None:
    result = verification.check_for(R8)(r8_item(bought))
    assert (result.outcome, result.code) == ("not_implemented", "no_commitment_bought")


def test_r8_without_a_full_read_since_the_row_opened_it_cannot_tell() -> None:
    check = verification.check_for(R8)
    for read_at in (None, OPENED - timedelta(hours=1), OPENED):
        assert check(r8_item(read_at=read_at)).code == "commitments_not_read", read_at
    # A plan seen by a partial read is still seen.
    assert check(r8_item(plan(), read_at=None)).code == "commitment_bought"


def test_r8_the_offer_gone_without_a_purchase_expires() -> None:
    """Shape 41. Before: verified with ``rule_no_longer_applies``."""
    assert outcome(r8_item(status="new", stale=True)) == ("expired", "no_commitment_bought")
    assert outcome(r8_item(status="new", stale=True, read_at=None)) == (
        "expired", "commitments_not_read")  # fmt: skip
    assert outcome(r8_item(plan(), status="new", stale=True)) == ("verified", "commitment_bought")
    # Marked done: verified once the plan is seen; not verified meanwhile, and it waits.
    done = r8_item(status="done", done_at=NOW - timedelta(hours=80), stale=True)
    assert outcome(done) == ("not_verified", "no_commitment_bought")
    assert outcome(replace(done, commitments=(plan(),))) == ("verified", "commitment_bought")
    note = verification._note(done, verification.check_for(R8)(done), "expired")
    assert note == verification.EXPIRED_SAID["no_commitment_bought"]


# --- On the job's own path: the bills, the advisory, the refresh, the run ----------------------


def r8_row(owner_sql: Any, tenant: str) -> tuple[Any, ...]:
    return tuple(owner_sql(
        "SELECT id, status, verification->>'check', (verification->>'estimateUsdMonth')::numeric, "
        "savings_usd_month, (recommended_config->>'hourlyCommitmentUsd')::numeric "
        "FROM recommendation WHERE tenant_id = %s AND rule_id = %s", tenant, R8)[0])  # fmt: skip


async def advised(client: AsyncClient, login: Any, owner_sql: Any) -> tuple[Any, ...]:
    """A payer with 70 days of EC2 bills: R8 advises a Compute Savings Plan."""
    tenant, admin, connection = await healthy_workspace(client, login, owner_sql)
    last = datetime.now(UTC).date() - timedelta(days=1)
    for i in range(70):
        day = last - timedelta(days=i)
        bill_day(owner_sql, tenant, connection, day, 24 if day.weekday() >= 5 else 48)
    await run_analysis(uuid.UUID(tenant["id"]))
    assert r8_row(owner_sql, tenant["id"])[1:3] == ("new", None)
    return tenant, admin, connection


def complete_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake AWS refuses one Region's reservations, so every refresh is partial; here it
    lists the two Regions it answers in only, so a refresh reads every commitment."""
    monkeypatch.setattr(FakeEc2, "describe_regions", lambda self: {
        "Regions": [{"RegionName": r} for r in ("eu-west-2", "us-east-1")]})  # fmt: skip


async def test_r8_the_offer_gone_is_not_a_purchase(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bills stop (late, or the payer moved): the advisory offers nothing, and the run no
    longer finds R8. The refresh since the row opened missed a Region (partial): it cannot
    tell, and the row expires with words that say so. Read in full, with only the plan held
    from before (started 315 days ago): no purchase, expired. Before, verified and
    credited."""
    tenant, admin, _ = await advised(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("DELETE FROM cost_daily WHERE tenant_id = %s", tid)
    r = await client.post(f"/v1/tenants/{tid}/commitments/refresh", headers=admin)
    assert r.json()["status"] == "partial", r.text
    _, status, check, *_ = r8_row(owner_sql, tid)
    assert (status, check) == ("expired", "commitments_not_read")
    base = f"/v1/tenants/{tid}/recommendations"
    await nothing_counted(client, uuid.UUID(tid), base, admin)

    complete_reads(monkeypatch)
    owner_sql("UPDATE recommendation SET status = 'new' WHERE tenant_id = %s AND rule_id = %s",
              tid, R8)  # fmt: skip
    r = await client.post(f"/v1/tenants/{tid}/commitments/refresh", headers=admin)
    assert r.json()["status"] == "succeeded", r.text
    rec_id, status, check, *_ = r8_row(owner_sql, tid)
    assert (status, check) == ("expired", "no_commitment_bought")
    events = (await client.get(f"{base}/{rec_id}/events", headers=admin)).json()
    assert events[-1]["body"] == verification.EXPIRED_SAID["no_commitment_bought"]
    await nothing_counted(client, uuid.UUID(tid), base, admin)


async def test_r8_a_plan_bought_after_the_row_opened_is_verified(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The payer buys a USD 0.25 an hour Compute Savings Plan after the row opened. The
    refresh lists it (active, started now), the run after it verifies the row, credited in
    proportion to the hourly commitment the row advised."""
    tenant, admin, _ = await advised(client, login, owner_sql)
    tid = tenant["id"]
    complete_reads(monkeypatch)
    world.sp_end = datetime.now(UTC) + timedelta(days=365)  # started now, a 1-year plan
    r = await client.post(f"/v1/tenants/{tid}/commitments/refresh", headers=admin)
    assert r.json()["status"] == "succeeded", r.text
    _, status, check, estimate, savings, hourly = r8_row(owner_sql, tid)
    assert (status, check) == ("verified", "commitment_bought")
    assert float(estimate) == pytest.approx(float(savings) * min(1, 0.25 / float(hourly)), abs=0.01)


async def test_r8_a_plan_the_newest_read_no_longer_lists_is_not_held(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plan that started after the row opened, last listed before the newest read (returned
    since, say): not held, so not the fix. Listed again by a read: verified."""
    tenant, admin, _ = await advised(client, login, owner_sql)
    tid = uuid.UUID(tenant["id"])
    complete_reads(monkeypatch)
    r = await client.post(f"/v1/tenants/{tid}/commitments/refresh", headers=admin)
    assert r.json()["status"] == "succeeded", r.text
    assert r8_row(owner_sql, str(tid))[1:3] == ("new", None)  # still advised: no purchase yet
    owner_sql("UPDATE commitment SET starts_at = now(), last_seen_at = now() - interval '1 hour' "
              "WHERE tenant_id = %s AND kind = 'savings_plan'", str(tid))  # fmt: skip
    await verify_at(tid, datetime.now(UTC))
    assert r8_row(owner_sql, str(tid))[1] == "new"
    owner_sql("UPDATE commitment SET last_seen_at = now() WHERE tenant_id = %s "
              "AND kind = 'savings_plan'", str(tid))  # fmt: skip
    await verify_at(tid, datetime.now(UTC))
    assert r8_row(owner_sql, str(tid))[1:3] == ("verified", "commitment_bought")
