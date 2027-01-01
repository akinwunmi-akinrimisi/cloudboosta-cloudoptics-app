"""A rule fix is not the customer's fix (RULE-FIX-VERIFY, review of #259: S2; defect shape 25).

When we change a rule (a threshold, a filter), the open recommendations the changed rule no
longer finds were moved to ``verified`` (rules without a check of their own) or
``resolved_externally`` (the others) and could be counted as realised savings. Every stored
row now carries the version of the rule that last found it (``rule_version``, stamped by the
engine from the registry), and verification compares it with the rule's current version:

- open, no longer found, rule changed since: ``expired`` with check ``rule_changed``; not
  counted as done or as a saving, and reopened if the changed rule finds it again;
- marked done, rule changed since: verified only from evidence (the resource is gone, the
  rule's own check sees the change, the bill shows the charge stopped), never from the rule
  no longer finding it. A rule without a check of its own cannot confirm it: not verified
  after 72 hours, saying so, and expired 10 days after it was marked done (review of #269,
  round 1: S1).

The shared engine path (which resources are read, how a finding is keyed) has a version of
its own, ``ENGINE_VERSION``, stored on every row: a row stored by another engine version is
read as found by a changed rule (review of #269, round 1: S2).
"""

import types
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from test_inventory import setup, world  # noqa: F401 - fixture
from test_verification import LATER, NOW, item, pick, scanned, status_of, verify_at

from cloudoptics.analysis import engine, registry
from cloudoptics.analysis.registry import RuleSpec
from cloudoptics.analysis.rules import Candidate, Context, Resource
from cloudoptics.analysis.settings import RuleSettings
from cloudoptics.inventory import scanner
from cloudoptics.metrics import puller
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.recommendations import queries, verification
from cloudoptics.recommendations.verification import BillDay, Check, Item

DONE_AT = NOW - timedelta(hours=80)  # marked done more than 72 hours ago
EXPIRED_NOTE = (
    "Cloudoptics has changed how it checks for this since it found it, and no longer finds it. "
    "It was not counted as done or as a saving, and opens again if Cloudoptics finds it again."
)
# Marked done, and the changed rule cannot confirm it (review of #269, round 1: S1).
NOT_VERIFIED_NOTE = (
    "Marked done more than 72 hours ago. Cloudoptics has changed how it checks for this since "
    "it found it, so the rule cannot confirm the change, and it is not counted as a saving. It "
    "expires 10 days after it was marked done."
)
DONE_EXPIRED_NOTE = (
    "Marked done, but Cloudoptics has changed how it checks for this since it found it, and "
    "nothing confirmed the change within 10 days of it being marked done. It was not counted as "
    "a saving, and opens again if Cloudoptics finds it again."
)


def changed(i: Item, **kwargs: Any) -> Item:
    """The item, found by an older version of its rule than the one running now."""
    return replace(i, rule_changed=True, **kwargs)


def outcome(i: Item, now: datetime = NOW) -> tuple[str | None, str]:
    result = verification.check_item(i)
    return verification.decide(i, result, now), result.code


# Without a database: the check and the decision.


def test_an_open_item_the_changed_rule_no_longer_finds_expires() -> None:
    """Every kind of rule: without a check of its own (R7, a future one), from the bill alone
    (R6b, R8), with a check that only a deletion passes (R1, R2), or its own (R3)."""
    for rule in ("R99_future", "R7_schedule_ec2", "R2_idle_lb", "R1_unattached_ebs", "R3_gp2_gp3"):
        stale = item(rule, status="new", stale=True, config={"volumeType": "gp2"})
        assert outcome(changed(stale)) == ("expired", "rule_changed"), rule
    for rule in ("R6b_extended_support", "R8_savings_plan"):
        stale = replace(item(rule, status="assigned", stale=True, missing=True), bill_only=True)
        assert outcome(changed(stale)) == ("expired", "rule_changed"), rule
    # Turned off or tagged to be ignored as well: still not a fix.
    off = item("R99_future", status="in_progress", stale=True, suppressed=True)
    assert outcome(changed(off)) == ("expired", "rule_changed")

    # The same items found by the rule as it is now keep the decision they had.
    assert outcome(item("R99_future", status="new", stale=True)) == (
        "verified", "rule_no_longer_applies")  # fmt: skip
    assert outcome(item("R2_idle_lb", status="new", stale=True)) == (
        "resolved_externally", "unchanged")  # fmt: skip


def test_an_open_item_with_evidence_is_decided_from_the_evidence() -> None:
    """The resource gone, or the change the rule's own check looks for, is evidence whatever
    the rule now finds. Still found (or the daily check, which knows no run): nothing moves."""
    gone = changed(item("R99_future", status="new", stale=True, deleted=True))
    assert outcome(gone) == ("resolved_externally", "resource_gone")
    released = changed(item("R2_idle_eip", status="new", stale=True, missing=True))
    assert outcome(released) == ("resolved_externally", "address_released")
    gp3 = changed(item("R3_gp2_gp3", status="new", stale=True, config={"volumeType": "gp3"}))
    assert outcome(gp3) == ("verified", "volume_type_gp3")
    stopped = changed(item("R4_idle_ec2", status="new", stale=True, state="stopped"))
    assert outcome(stopped) == ("verified", "instance_stopped")
    assert outcome(changed(item("R99_future", status="new"))) == (None, "unchanged")
    # A server terminated but still listed: its rule's own check sees it gone, as with the
    # rule unchanged (review of #269, round 1: N1). Resolved outside Cloudoptics, counted
    # only if its bills show the cost drop; not expired.
    for rule in ("R5_rightsize_ec2", "R6_newer_generation", "R6_graviton"):
        for state in ("terminated", "shutting-down"):
            ended = item(rule, status="new", stale=True, state=state)
            assert outcome(ended) == ("resolved_externally", "resource_gone"), (rule, state)
            assert outcome(changed(ended)) == ("resolved_externally", "resource_gone"), (
                rule,
                state,
            )


def _nat(billed: dict[str, float], status: str = "done") -> Item:
    days = [date(2026, 11, d) for d in (15, 16, 17)]
    bill = tuple(BillDay(d, True, billed) for d in days)
    i = item("R10_idle_nat", status=status, done_at=DONE_AT, stale=True, missing=True)
    return changed(i, bill_only=True, bill=bill)


def test_an_item_marked_done_whose_rule_changed_is_verified_only_from_evidence() -> None:
    """Marked done: the rule no longer finding it says nothing (``rule_no_longer_applies``
    is never the reason); the resource gone, the rule's own check or the bill decide."""
    # Not found, nothing seen, no check of its own: not verified after 72 hours, saying the
    # rule cannot confirm it (the old rule: verified). The daily check, which knows no run, the
    # same.
    plain = item("R99_future", done_at=DONE_AT, stale=True)
    assert outcome(plain) == ("verified", "rule_no_longer_applies")
    assert outcome(changed(plain)) == ("not_verified", "rule_changed")
    assert outcome(changed(plain, stale=False)) == ("not_verified", "rule_changed")
    bill_only = replace(item("R6b_extended_support", done_at=DONE_AT, stale=True, missing=True),
                        bill_only=True)  # fmt: skip
    assert outcome(bill_only) == ("verified", "rule_no_longer_applies")
    assert outcome(changed(bill_only)) == ("not_verified", "rule_changed")
    assert outcome(changed(plain, status="not_verified")) == (None, "rule_changed")
    # The resource is gone: verified.
    gone = changed(item("R99_future", done_at=DONE_AT, stale=True, deleted=True))
    assert outcome(gone) == ("verified", "resource_gone")
    # The rule's own check sees the change: verified; it does not: not verified.
    gp3 = item("R3_gp2_gp3", done_at=DONE_AT, stale=True, config={"volumeType": "gp3"})
    assert outcome(changed(gp3)) == ("verified", "volume_type_gp3")
    gp2 = item("R3_gp2_gp3", done_at=DONE_AT, stale=True, config={"volumeType": "gp2"})
    assert outcome(changed(gp2)) == ("not_verified", "unchanged")
    # The bill shows the charge stopped on both complete days: verified; still billed: not
    # (its check reads the bill whatever the rule finds, so later days can still verify it).
    assert outcome(_nat({})) == ("verified", "nat_gateway_not_billed")
    assert outcome(_nat({"NatGateway-Hours": 24.0})) == ("not_verified", "unchanged")
    # Open, and the bill shows the charge stopped: verified too (found done, not marked).
    assert outcome(_nat({}, status="new")) == ("verified", "nat_gateway_not_billed")
    assert outcome(_nat({"NatGateway-Hours": 24.0}, status="new")) == ("expired", "rule_changed")


def test_marked_done_and_the_changed_rule_cannot_confirm_it_it_expires_after_10_days() -> None:
    """Review of #269, round 1: S1. R6b and R8 have no check of their own and no resource to
    watch, so once their rule changed nothing can confirm a row marked done (R7 and the other
    clouds' rules: only its removal). It was stuck in ``not_verified``, told "verified as soon
    as a scan sees it". It now says the rule cannot confirm it, and expires 10 days after it was
    marked done: never credited, reopened if the rule finds it again. A rule with a check of its
    own (R3) or a bill check (R10) keeps waiting for it, as any unconfirmed fix."""
    ends = verification.RULE_CHANGED_FOR
    assert ends == timedelta(days=10)
    cases = {
        "R6b_extended_support": {"missing": True},
        "R8_savings_plan": {"missing": True},
        "R7_schedule_ec2": {},
        "GCP1_idle_vm": {},
    }
    for rule, kwargs in cases.items():
        for status in ("done", "not_verified"):
            for stale in (True, False):  # after a run, or the daily check
                i = changed(item(rule, status=status, done_at=NOW - ends, stale=stale, **kwargs),
                            bill_only="missing" in kwargs)  # fmt: skip
                assert outcome(i) == ("expired", "rule_changed"), (rule, status, stale)
                before = "not_verified" if status == "done" else None
                assert outcome(i, NOW - timedelta(seconds=1)) == (before, "rule_changed"), rule
                assert verification._note(i, verification.RULE_CHANGED, "expired") == (
                    DONE_EXPIRED_NOTE)  # fmt: skip
        # Removed meanwhile (a resource it watches): verified from that.
        if not kwargs:
            gone = changed(item(rule, status="not_verified", done_at=NOW - ends, deleted=True))
            assert outcome(gone) == ("verified", "resource_gone")
    # Its own check, or the bill, can still see the change later: no end.
    gp2 = changed(item("R3_gp2_gp3", status="not_verified", done_at=NOW - timedelta(days=30),
                       stale=True, config={"volumeType": "gp2"}))  # fmt: skip
    assert outcome(gp2) == (None, "unchanged")
    nat = replace(_nat({"NatGateway-Hours": 24.0}, status="not_verified"),
                  done_at=NOW - timedelta(days=30))  # fmt: skip
    assert outcome(nat) == (None, "unchanged")
    # The words: no promise a scan will verify it.
    nv = changed(item("R8_savings_plan", done_at=DONE_AT, stale=True, missing=True),
                 bill_only=True)  # fmt: skip
    note = verification._note(nv, verification.RULE_CHANGED, "not_verified")
    assert note == verification.NOT_VERIFIED_SAID["rule_changed"] == NOT_VERIFIED_NOTE
    assert f"{ends.days} days" in note and "verified as soon as" not in note


def _row(rule_id: str, version: int, engine_version: str | None = None) -> types.SimpleNamespace:
    seen = NOW - timedelta(hours=1)
    return types.SimpleNamespace(
        id=uuid.uuid4(), rule_id=rule_id, rule_version=version, status="new",
        account_id="111122223333", resource_id="i-1", provider="aws", region_id="eu-west-1",
        current_config={}, recommended_config={}, cost_now_usd_month=10, savings_usd_month=10,
        fix={}, baseline=None, done_at=None, generation_id=1, resource_ref=uuid.uuid4(),
        sid=uuid.uuid4(), resource_type="ec2_instance", state="running", config={}, tags={},
        arn=None, state_since=seen, last_seen_at=seen, deleted_at=None,
        engine_version=engine_version or registry.ENGINE_VERSION,
    )  # fmt: skip


def test_the_rule_changed_when_its_version_differs_or_it_was_retired() -> None:
    """Older (a fix since), newer (the code was rolled back) or no longer registered (the
    rule was removed): the rule running now is not the one that found the row. Nor is it when
    another version of the shared engine path stored the row (review of #269, round 1: S2)."""
    versions = {"R7_schedule_ec2": 2}
    engine_now = registry.ENGINE_VERSION

    def rule_changed(rule_id: str, version: int, engine_version: str = engine_now) -> bool:
        row = _row(rule_id, version, engine_version)
        return verification._item(row, 2, RuleSettings(), versions, engine_now).rule_changed

    assert not rule_changed("R7_schedule_ec2", 2)
    assert rule_changed("R7_schedule_ec2", 1)
    assert rule_changed("R7_schedule_ec2", 3)
    assert rule_changed("R9_retired", 1)
    assert rule_changed("R7_schedule_ec2", 2, "2020.1.1")


def test_every_check_code_has_its_words_and_rule_changed_says_why_it_expired() -> None:
    assert Check("not_implemented", "rule_changed") == verification.RULE_CHANGED
    assert "rule_changed" in verification.SAID
    i = changed(item("R7_schedule_ec2", status="new", stale=True))
    assert verification._note(i, verification.RULE_CHANGED, "expired") == EXPIRED_NOTE
    assert "rule_changed" in verification.NOT_VERIFIED_SAID


# Against the database, on the job's own path (``engine.run_analysis`` and its verification).


# The registry as the code has it (``monkeypatch`` puts it back after each test).
REAL_RULES = registry.all_rules


def next_version(drop: dict[str, set[str]]) -> Any:
    """``registry.all_rules`` with the rules in ``drop`` at their next version: the fixed rule
    no longer finds the resources listed for it (none listed: it finds them all again)."""
    real = REAL_RULES()

    def fixed(spec: RuleSpec, gone: set[str]) -> RuleSpec:
        assert spec.evaluate is not None
        inner = spec.evaluate

        def evaluate(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
            return (c for c in inner(ctx, resources) if c.resource.resource_id not in gone)

        return replace(spec, version=spec.version + 1, evaluate=evaluate)

    specs = tuple(
        fixed(s, drop[next(r for r in s.rule_ids if r in drop)])
        if any(r in drop for r in s.rule_ids)
        else s
        for s in real
    )
    return lambda: specs


def row(owner_sql, rec_id: str) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    return tuple(
        owner_sql(
            "SELECT status, verification->>'check', realised_savings_usd_month, rule_version "
            "FROM recommendation WHERE id = %s",
            rec_id,
        )[0]
    )


async def nothing_counted(client: AsyncClient, tid: uuid.UUID, base: str, headers: Any) -> None:
    """No realised or estimated saving, nothing verified, and no "marked done" or "verified"
    line in the period the monthly report and the weekly digest read."""
    assert (await verify_at(tid, datetime.now(UTC)))["measured"] == 0
    summary = (await client.get(f"{base}/summary", headers=headers)).json()
    assert summary["verifiedCount"] == 0
    assert summary["realisedSavingsUsdMonth"] == 0
    assert summary["estimatedRealisedUsdMonth"] == 0
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tid)
        period = await queries.period(
            session, datetime.now(UTC) - timedelta(days=31), datetime.now(UTC) + timedelta(days=1)
        )
    assert (period.done_count, period.verified_count, period.realised_usd_month) == (0, 0, 0)


async def schedule_world(client: AsyncClient, login, owner_sql, world):  # type: ignore[no-untyped-def]  # noqa: F811
    """A scanned account with a staging server R7 schedules (``test_schedule_rule``)."""
    tenant, connection, _, headers = await setup(client, login, owner_sql)
    world.no_access = {"555555555555"}
    tid, cid = uuid.UUID(tenant), uuid.UUID(connection)
    assert await scanner.scan_connection(tid, cid) == "succeeded"
    owner_sql(
        "UPDATE resource SET state = 'running', tags = '{\"Environment\": \"staging\"}' "
        "WHERE resource_id = 'i-eu-west-1-1' AND tenant_id = %s",
        tenant,
    )
    world.metric_values = {"CPUUtilization": 40.0, "NetworkIn": 1e8, "DatabaseConnections": 3.0}
    await puller.pull_connection(tid, cid, now=datetime.now(UTC))
    await engine.run_analysis(tid, now=datetime.now(UTC))
    base = f"/v1/tenants/{tenant}/recommendations"
    recs = (await client.get(f"{base}?alternatives=true", headers=headers)).json()
    [r7] = [r for r in recs if r["ruleId"] == "R7_schedule_ec2"]
    return tid, headers, base, r7


async def test_a_rule_fix_expires_the_open_items_it_no_longer_finds(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R7 has no check of its own: before, the row was verified and credited its estimate.
    It expires now, nothing is counted, and it opens again when the rule finds it again,
    stamped with the rule's new version."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    assert row(owner_sql, r7["id"]) == ("new", None, None, 1)

    monkeypatch.setattr(registry, "all_rules", next_version({"R7_schedule_ec2": {"i-eu-west-1-1"}}))
    result = await engine.run_analysis(tid, now=datetime.now(UTC))
    assert result["expired"] == 1 and result["verified"] == 0
    assert row(owner_sql, r7["id"]) == ("expired", "rule_changed", None, 1)
    events = (await client.get(f"{base}/{r7['id']}/events", headers=headers)).json()
    assert (events[-1]["toStatus"], events[-1]["actorId"], events[-1]["body"]) == (
        "expired", None, EXPIRED_NOTE)  # fmt: skip
    assert owner_sql(
        "SELECT after->>'status', after->>'check' FROM audit_log WHERE target_id = %s "
        "AND actor_type = 'system'",
        r7["id"],
    ) == [("expired", "rule_changed")]
    await nothing_counted(client, tid, base, headers)

    # The changed rule finds it again: open again, with the new version.
    monkeypatch.setattr(registry, "all_rules", next_version({"R7_schedule_ec2": set()}))
    await engine.run_analysis(tid, now=datetime.now(UTC))
    assert row(owner_sql, r7["id"]) == ("new", "rule_changed", None, 2)


async def test_a_rule_fix_is_not_a_change_made_outside_cloudoptics(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2's check passes only when the load balancer is deleted: before, a row the fixed rule
    no longer found was "resolved outside Cloudoptics". It expires now; one deleted in AWS
    at the same time is still resolved outside Cloudoptics (the evidence decides)."""
    tid, _, _, _, _, recs = await scanned(client, login, owner_sql, world)
    lb = pick(recs, "R2_idle_lb")
    other = pick(recs, "R2_idle_lb", "af-south-1")
    owner_sql(
        "UPDATE resource SET deleted_at = now() WHERE resource_id = 'idle' "
        "AND region_id = 'af-south-1' AND tenant_id = %s",
        str(tid),
    )
    monkeypatch.setattr(registry, "all_rules", next_version({"R2_idle_lb": {"idle"}}))
    await engine.run_analysis(tid, now=LATER)
    assert row(owner_sql, lb["id"]) == ("expired", "rule_changed", None, 1)
    assert status_of(owner_sql, other["id"]) == "resolved_externally"


async def test_marked_done_and_the_rule_changed_only_evidence_verifies_it(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Marked done four days ago; the fixed rule no longer finds the server: not verified
    (before: verified, the rule's absence read as the fix). Then the server is deleted in
    AWS: verified from that."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    r = await client.patch(f"{base}/{r7['id']}", json={"status": "done"}, headers=headers)
    assert r.status_code == 200, r.text
    owner_sql(
        "UPDATE recommendation SET done_at = now() - interval '4 days' WHERE id = %s", r7["id"]
    )
    monkeypatch.setattr(registry, "all_rules", next_version({"R7_schedule_ec2": {"i-eu-west-1-1"}}))
    await engine.run_analysis(tid, now=datetime.now(UTC))
    assert row(owner_sql, r7["id"])[:3] == ("not_verified", "rule_changed", None)
    events = (await client.get(f"{base}/{r7['id']}/events", headers=headers)).json()
    assert (events[-1]["toStatus"], events[-1]["body"]) == ("not_verified", NOT_VERIFIED_NOTE)
    # The daily check keeps the reason (the page shows its words by it).
    await verify_at(tid, datetime.now(UTC))
    assert row(owner_sql, r7["id"])[:2] == ("not_verified", "rule_changed")
    await nothing_counted(client, tid, base, headers)

    owner_sql(
        "UPDATE resource SET deleted_at = now() WHERE resource_id = 'i-eu-west-1-1' "
        "AND tenant_id = %s",
        str(tid),
    )
    await verify_at(tid, datetime.now(UTC))
    assert row(owner_sql, r7["id"])[:2] == ("verified", "resource_gone")


async def test_marked_done_and_the_changed_rule_cannot_confirm_it_it_expires(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review of #269, round 1: S1. Marked done, and the fixed rule no longer finds it: not
    verified, then expired 10 days after it was marked done, on the job's own path; nothing
    counted at any point. The rule finds it again: open again, at the new version."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    await client.patch(f"{base}/{r7['id']}", json={"status": "done"}, headers=headers)
    owner_sql(
        "UPDATE recommendation SET done_at = now() - interval '4 days' WHERE id = %s", r7["id"]
    )
    monkeypatch.setattr(registry, "all_rules", next_version({"R7_schedule_ec2": {"i-eu-west-1-1"}}))
    await engine.run_analysis(tid, now=datetime.now(UTC))
    assert row(owner_sql, r7["id"])[:2] == ("not_verified", "rule_changed")
    owner_sql(
        "UPDATE recommendation SET done_at = now() - interval '10 days' WHERE id = %s", r7["id"]
    )
    result = await engine.run_analysis(tid, now=datetime.now(UTC))
    assert result["expired"] == 1 and result["verified"] == 0
    assert row(owner_sql, r7["id"]) == ("expired", "rule_changed", None, 1)
    events = (await client.get(f"{base}/{r7['id']}/events", headers=headers)).json()
    assert (events[-1]["fromStatus"], events[-1]["toStatus"], events[-1]["body"]) == (
        "not_verified", "expired", DONE_EXPIRED_NOTE)  # fmt: skip
    await nothing_counted(client, tid, base, headers)

    monkeypatch.setattr(registry, "all_rules", next_version({"R7_schedule_ec2": set()}))
    await engine.run_analysis(tid, now=datetime.now(UTC))
    assert row(owner_sql, r7["id"])[:2] == ("new", "rule_changed")
    assert row(owner_sql, r7["id"])[3] == 2


async def test_an_engine_change_is_a_rule_change_for_every_rule(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review of #269, round 1: S2. A change to the shared path (here the resources the engine
    reads) under a new ``ENGINE_VERSION``: R7, which has no check of its own, no longer finds
    the server. Before, the row was verified and credited its estimate at an unchanged rule
    version. It expires now; rows still found carry the new engine version."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    assert owner_sql("SELECT engine_version FROM recommendation WHERE id = %s", r7["id"]) == [
        (registry.ENGINE_VERSION,)
    ]
    real_load = engine._load

    async def load(session: Any) -> list[Resource]:
        return [r for r in await real_load(session) if r.resource_id != "i-eu-west-1-1"]

    monkeypatch.setattr(engine, "_load", load)
    monkeypatch.setattr(registry, "ENGINE_VERSION", "2999.1.1")
    result = await engine.run_analysis(tid, now=datetime.now(UTC))
    assert result["verified"] == 0
    assert row(owner_sql, r7["id"]) == ("expired", "rule_changed", None, 1)
    assert owner_sql(
        "SELECT count(*) > 0 FROM recommendation WHERE engine_version = '2999.1.1' "
        "AND tenant_id = %s",
        str(tid),
    ) == [(True,)]
    await nothing_counted(client, tid, base, headers)


async def test_marked_done_and_the_rule_changed_its_own_check_verifies_it(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3's own check reads the volume type: gp3 in the scan verifies it, whatever the
    changed rule finds."""
    tid, _, _, headers, base, recs = await scanned(client, login, owner_sql, world)
    gp3 = pick(recs, "R3_gp2_gp3")
    await client.patch(f"{base}/{gp3['id']}", json={"status": "done"}, headers=headers)
    owner_sql(
        "UPDATE resource SET config = jsonb_set(config, '{volumeType}', '\"gp3\"') "
        "WHERE resource_id = 'vol-loose' AND region_id = 'eu-west-1' AND tenant_id = %s",
        str(tid),
    )
    monkeypatch.setattr(registry, "all_rules", next_version({"R3_gp2_gp3": {"vol-loose"}}))
    await engine.run_analysis(tid, now=LATER)
    assert row(owner_sql, gp3["id"])[:2] == ("verified", "volume_type_gp3")
