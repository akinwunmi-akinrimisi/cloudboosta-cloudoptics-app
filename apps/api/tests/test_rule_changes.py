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
  no longer finding it. A rule without a check of its own cannot confirm it once the latest
  run no longer finds it: not verified after 72 hours, saying so, and expired 10 days after
  it was marked done (review of #269, round 1: S1). A row the latest run still found waits
  for a run under the new version, in the daily check too (round 2: S-r1-1).

The shared engine path (which resources are read, how a finding is keyed) has a version of
its own, ``ENGINE_VERSION``, stored on every row: a row stored by another engine version is
read as found by a changed rule (review of #269, round 1: S2).

A row the run opens again forgets its earlier mark (``done_at``, the baseline, the
verification), as a reopen by hand does (review of #269, round 2: S-r1-2).

A run stores above the newest generation stored, whatever the worker's clock, and the daily
check reads the newest run only for rows whose rule changed (review of #269, round 3: S-r2-1).
A run and the daily check hold the workspace's lock in the database, so two never interleave,
even a stalled job queued again while its worker still runs (round 3 re-verify: n-r3-1).
"""

import asyncio
import re
import types
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from test_inventory import setup, world  # noqa: F401 - fixture
from test_verification import LATER, NOW, item, pick, scanned, status_of, verify_at

from cloudoptics.analysis import engine, registry
from cloudoptics.analysis.registry import RuleSpec
from cloudoptics.analysis.rules import Candidate, Context, Resource
from cloudoptics.analysis.settings import RuleSettings
from cloudoptics.inventory import scanner
from cloudoptics.metrics import puller
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.recommendations import queries, routes, verification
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
# Plainly: not confirmed after our rule changed, not counted, never credited later (review of
# #269, round 2: n-r1-3).
DONE_EXPIRED_NOTE = (
    "Marked done, but Cloudoptics changed how it checks for this and could not confirm the "
    "change within 10 days. It is not counted in your savings and will not be credited later. "
    "It opens again if Cloudoptics finds it again."
)


def changed(i: Item, **kwargs: Any) -> Item:
    """The item, found by an older version of its rule than the one running now."""
    return replace(i, rule_changed=True, **kwargs)


def outcome(i: Item, now: datetime = NOW) -> tuple[str | None, str]:
    result = verification.check_item(i)
    return verification.decide(i, result, now), result.code


# Without a database: the check and the decision.


def test_an_open_item_the_changed_rule_no_longer_finds_expires() -> None:
    """Every kind of rule: without a check of its own (a future one), with a check that only
    a deletion passes (R1, R2), its own (R3; R7 reads its tag), or from the bill or the
    commitments alone (R6b, R8; OWN-CHECKS)."""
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
    # rule cannot confirm it (the old rule: verified).
    plain = item("R99_future", done_at=DONE_AT, stale=True)
    assert outcome(plain) == ("verified", "rule_no_longer_applies")
    assert outcome(changed(plain)) == ("not_verified", "rule_changed")
    # Still found by the latest run, and read before a run under the new version (the daily
    # check after a deploy): the last scan shows no change, and that is all it says (review
    # of #269, round 2: S-r1-1).
    assert outcome(changed(plain, stale=False)) == ("not_verified", "unchanged")
    # Known from the bill alone, without a check of its own (R6b and R8 check theirs since
    # OWN-CHECKS: test_own_checks.py).
    bill_only = replace(item("R99_future", done_at=DONE_AT, stale=True, missing=True),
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
    """Review of #269, round 1: S1. A rule without a check of its own and no resource to
    watch (then R6b and R8; here a future rule known from the bill alone) cannot confirm a row
    marked done once it changed (the other clouds' rules: only its removal). It was stuck in
    ``not_verified``, told "verified as soon as a scan sees it". It now says the rule cannot
    confirm it, and expires 10 days after it was marked done: never credited, reopened if the
    rule finds it again. A rule with a check of its own (R3, and R6b, R7, R8 since OWN-CHECKS)
    or a bill check (R10) keeps waiting for it, as any unconfirmed fix."""
    ends = verification.RULE_CHANGED_FOR
    assert ends == timedelta(days=10)
    cases = {
        "R99_future": {"missing": True},
        "GCP1_idle_vm": {},
        "DO4_idle_droplet": {},
    }
    for rule, kwargs in cases.items():
        for status in ("done", "not_verified"):
            # The latest run no longer found it (after that run, and in the daily check).
            i = changed(item(rule, status=status, done_at=NOW - ends, stale=True, **kwargs),
                        bill_only="missing" in kwargs)  # fmt: skip
            assert outcome(i) == ("expired", "rule_changed"), (rule, status)
            before = "not_verified" if status == "done" else None
            assert outcome(i, NOW - timedelta(seconds=1)) == (before, "rule_changed"), rule
            assert verification._note(i, verification.RULE_CHANGED, "expired") == (
                DONE_EXPIRED_NOTE)  # fmt: skip
            # The latest run still found it, under the old version: the daily check after a
            # deploy and before a run, or a workspace whose connection failed, which gets no
            # run. Nothing shows the new version no longer finds it, so it never ends on that
            # (review of #269, round 2: S-r1-1).
            found = replace(i, stale=False)
            for later in (NOW, NOW + timedelta(days=365)):
                assert outcome(found, later) == (before, "unchanged"), (rule, status, later)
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
    # R6b, R7 and R8 check the fix themselves (OWN-CHECKS): the bill, the tag, the purchase.
    for rule, kwargs, code in (
        ("R6b_extended_support", {"missing": True}, "unchanged"),
        ("R8_savings_plan", {"missing": True}, "commitments_not_read"),
        ("R7_schedule_ec2", {}, "not_scanned_since"),
    ):
        own = changed(item(rule, status="not_verified", done_at=NOW - ends, stale=True, **kwargs),
                      bill_only="missing" in kwargs)  # fmt: skip
        assert outcome(own) == (None, code), rule
    # The words: no promise a scan will verify it.
    nv = changed(item("R99_future", done_at=DONE_AT, stale=True, missing=True),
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
        first_detected_at=seen - timedelta(days=1), settings_fingerprint=None,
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


def _cleared(sql: Any, reopening: str) -> set[str]:
    """The columns ``sql`` sets to NULL when a row opens again: each ``col = CASE ... END``
    whose branch for ``reopening`` is NULL."""
    found = re.findall(r"(\w+) = CASE (.*?) END", str(sql), re.S)
    return {column for column, body in found if f"{reopening} THEN NULL" in body}


def test_a_row_the_run_opens_again_forgets_its_mark_as_a_reopen_by_hand_does() -> None:
    """Review of #269, round 2: S-r1-2. A reopen by hand (``SET_STATUS``: any move back to
    open) forgets the earlier mark, its check and its saving. The run, opening an expired or
    resolved row again, forgot only the change date and the saving: a done row that expired
    and was found again kept ``done_at``, and a later close was dated from the old mark."""
    by_hand = _cleared(routes.SET_STATUS, "WHEN :reset")
    by_run = _cleared(
        engine.UPSERT, "WHEN recommendation.status IN ('resolved_externally', 'expired')"
    )
    assert by_hand == by_run == {
        "done_at", "baseline", "verification", "verified_at", "changed_at",
        "realised_savings_usd_month", "realised_basis", "realised_at",
    }  # fmt: skip


# Against the database, on the job's own path (``engine.run_analysis`` and its verification).


# The registry as the code has it (``monkeypatch`` puts it back after each test).
REAL_RULES = registry.all_rules
REAL_ENGINE = registry.ENGINE_VERSION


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


@pytest.fixture
def r7_without_its_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """R7 as a rule without a check of its own, as the other clouds' rules are (their scans
    are not in this test world). R7 reads its schedule tag itself since OWN-CHECKS
    (test_own_checks.py)."""
    monkeypatch.delitem(verification.CHECKS, "R7_schedule_ec2")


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
    """Before, the row was verified and credited its estimate (R7 had no check of its own;
    now no scan since the row opened shows its tag). It expires now, nothing is counted, and
    it opens again when the rule finds it again, stamped with the rule's new version."""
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

    # The changed rule finds it again: open again, with the new version, and without the old
    # check (review of #269, round 2: S-r1-2).
    monkeypatch.setattr(registry, "all_rules", next_version({"R7_schedule_ec2": set()}))
    await engine.run_analysis(tid, now=datetime.now(UTC))
    assert row(owner_sql, r7["id"]) == ("new", None, None, 2)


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
    r7_without_its_check: None,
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
    r7_without_its_check: None,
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
    assert row(owner_sql, r7["id"]) == ("new", None, None, 2)


async def test_an_engine_change_is_a_rule_change_for_every_rule(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review of #269, round 1: S2. A change to the shared path (here the resources the engine
    reads) under a new ``ENGINE_VERSION``: R7 no longer finds the server, and no scan since
    the row opened shows its tag. Before, the row was verified and credited its estimate at an
    unchanged rule version. It expires now; rows still found carry the new engine version."""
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


async def done_days_ago(  # type: ignore[no-untyped-def]
    client: AsyncClient, owner_sql, headers: Any, base: str, rec_id: str, days: int
) -> None:
    r = await client.patch(f"{base}/{rec_id}", json={"status": "done"}, headers=headers)
    assert r.status_code == 200, r.text
    owner_sql(
        "UPDATE recommendation SET done_at = now() - %s * interval '1 day', "
        "first_detected_at = now() - (%s + 1) * interval '1 day' WHERE id = %s",
        days,
        days,
        rec_id,
    )


def deploy(monkeypatch: pytest.MonkeyPatch, kind: str, gone: set[str] | None = None) -> None:
    """R7 at its next version, no longer finding ``gone`` (``rule``), or a new version of the
    shared engine path (``engine``)."""
    if kind == "rule":
        monkeypatch.setattr(registry, "all_rules", next_version({"R7_schedule_ec2": gone or set()}))
    else:
        monkeypatch.setattr(registry, "ENGINE_VERSION", "2999.1.1")


def moves(owner_sql, rec_id: str) -> list[str]:  # type: ignore[no-untyped-def]
    return [
        to
        for (to,) in owner_sql(
            "SELECT to_status FROM recommendation_event WHERE recommendation_id = %s "
            "AND kind = 'status_changed' ORDER BY created_at",
            rec_id,
        )
    ]


@pytest.mark.parametrize("kind", ["rule", "engine"])
async def test_after_a_version_bump_the_daily_check_waits_for_a_run(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """Review of #269, round 2: S-r1-1 (the reviewer's probe A). Marked done 11 days ago, and
    R7 still finds the server (untagged: its own check sees no change). A deploy bumps R7's
    version or ``ENGINE_VERSION``, and the daily check (06:23 UTC) runs before the next
    analysis run: every row still carries the old version, so each reads as found by a changed
    rule. Before,
    the row expired at once, told nothing confirmed the change, and the run then opened it
    again as new: the customer's mark was lost. Only a run shows what the new version no
    longer finds, so the row stays not verified, as the last scan shows, and the run stamps it
    with the new version."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    await done_days_ago(client, owner_sql, headers, base, r7["id"], 11)
    await verify_at(tid, datetime.now(UTC))
    assert row(owner_sql, r7["id"]) == ("not_verified", "unchanged", None, 1)

    deploy(monkeypatch, kind)
    assert (await verify_at(tid, datetime.now(UTC)))["expired"] == 0
    assert row(owner_sql, r7["id"]) == ("not_verified", "unchanged", None, 1)

    await engine.run_analysis(tid, now=datetime.now(UTC))
    await verify_at(tid, datetime.now(UTC))
    assert row(owner_sql, r7["id"])[:3] == ("not_verified", "unchanged", None)
    stamped = (2, REAL_ENGINE) if kind == "rule" else (1, "2999.1.1")
    assert owner_sql(
        "SELECT rule_version, engine_version FROM recommendation WHERE id = %s", r7["id"]
    ) == [stamped]
    assert moves(owner_sql, r7["id"]) == ["done", "not_verified"]
    await nothing_counted(client, tid, base, headers)


async def test_a_workspace_whose_connection_failed_keeps_its_done_rows_through_a_bump(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review of #269, round 2: S-r1-1. The daily check verifies every workspace with a
    connection that is not disconnected (``jobs.poll``), but scans, and so runs, need a usable
    one: a workspace whose credentials lapsed gets no run after a deploy. Its done rows were
    expired by the daily check and stayed so. They now keep what the last scan showed, for as
    long as the connection stays failed."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    await done_days_ago(client, owner_sql, headers, base, r7["id"], 11)
    owner_sql("UPDATE cloud_connection SET status = 'failed' WHERE tenant_id = %s", str(tid))
    deploy(monkeypatch, "rule")
    deploy(monkeypatch, "engine")
    for days in (0, 1, 30):
        assert (await verify_at(tid, datetime.now(UTC) + timedelta(days=days)))["expired"] == 0
        assert row(owner_sql, r7["id"]) == ("not_verified", "unchanged", None, 1), days
    assert moves(owner_sql, r7["id"]) == ["done", "not_verified"]


async def test_a_done_row_that_expired_and_opened_again_is_dated_from_its_own_close(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    r7_without_its_check: None,
) -> None:
    """Review of #269, round 2: S-r1-2 (the reviewer's probe B). Marked done 11 days ago (21
    Dec); the fixed rule no longer finds the server, so the row expires; the rule finds it
    again, and the run opens it again; then the server is deleted in AWS (1 Jan). The row
    kept its ``done_at``, so the close was dated 21 Dec and the realised saving read the bills
    around that day. It now forgets the mark when it opens again, as a reopen by hand does,
    and the close is dated from the deletion."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    await done_days_ago(client, owner_sql, headers, base, r7["id"], 11)
    deploy(monkeypatch, "rule", {"i-eu-west-1-1"})
    await engine.run_analysis(tid, now=datetime.now(UTC))
    assert row(owner_sql, r7["id"])[:2] == ("expired", "rule_changed")

    deploy(monkeypatch, "rule")
    await engine.run_analysis(tid, now=datetime.now(UTC))
    assert owner_sql(
        "SELECT status, done_at, baseline, verification, verified_at, changed_at, "
        "realised_savings_usd_month, realised_basis, realised_at FROM recommendation "
        "WHERE id = %s",
        r7["id"],
    ) == [("new", None, None, None, None, None, None, None, None)]
    rec = (await client.get(f"{base}/{r7['id']}", headers=headers)).json()
    assert (rec["status"], rec["doneAt"], rec["verification"]) == ("new", None, None)

    owner_sql(
        "UPDATE resource SET deleted_at = now() WHERE resource_id = 'i-eu-west-1-1' "
        "AND tenant_id = %s",
        str(tid),
    )
    await verify_at(tid, datetime.now(UTC))
    # Dated from the deletion; with the old mark kept, the earlier of the two: the mark.
    assert owner_sql(
        "SELECT r.status, r.changed_at = s.deleted_at FROM recommendation r "
        "JOIN resource s ON s.id = r.resource_ref WHERE r.id = %s",
        r7["id"],
    ) == [("resolved_externally", True)]


def statuses(owner_sql, tid: uuid.UUID) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT id, rule_id, status, verification->>'check' FROM recommendation "
        "WHERE tenant_id = %s ORDER BY id",
        str(tid),
    )


def clock_ahead(owner_sql, tid: uuid.UUID) -> int:  # type: ignore[no-untyped-def]
    """The last run as if stored by a worker whose clock ran an hour ahead (a generation is
    the worker's clock when the run stores): its rows' generation, raised. Returns it."""
    owner_sql(
        "UPDATE recommendation SET generation_id = generation_id + 3600000 WHERE tenant_id = %s",
        str(tid),
    )
    [(newest,)] = owner_sql(
        "SELECT max(generation_id) FROM recommendation WHERE tenant_id = %s", str(tid)
    )
    return int(newest)


async def test_a_run_stores_above_the_newest_run_whatever_the_workers_clock(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
) -> None:
    """Review of #269, round 3: S-r2-1 (a). The daily check reads the highest generation as
    the latest run, and a generation was the worker's clock alone: after a run stored by a
    worker whose clock ran ahead, the next run stamped a lower one, and every row it found
    read as no longer found. A run now stores above the newest generation stored."""
    tid, _, _, r7 = await schedule_world(client, login, owner_sql, world)
    newest = clock_ahead(owner_sql, tid)
    await engine.run_analysis(tid, now=datetime.now(UTC))
    assert owner_sql("SELECT generation_id FROM recommendation WHERE id = %s", r7["id"]) == [
        (newest + 1,)
    ]


async def test_the_daily_check_leaves_rows_of_unchanged_rules_to_the_run(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
) -> None:
    """Review of #269, round 3: S-r2-1 (b). The daily check reads the newest run only for
    rows whose rule changed, to tell "no longer found" from "no run since the deploy"
    (S-r1-1). A row of an unchanged rule that the latest run did not find is closed by that
    run's own check, as before round 2, so the daily check leaves every such row alone: a
    generation it misreads can close, or credit, nothing."""
    tid, headers, base, _ = await schedule_world(client, login, owner_sql, world)
    owner_sql(
        "UPDATE recommendation SET generation_id = generation_id - 1 WHERE tenant_id = %s "
        "AND id <> (SELECT id FROM recommendation WHERE tenant_id = %s ORDER BY id LIMIT 1)",
        str(tid),
        str(tid),
    )
    before = statuses(owner_sql, tid)
    counts = await verify_at(tid, datetime.now(UTC))
    assert [counts[k] for k in ("verified", "not_verified", "resolved", "expired")] == [0] * 4
    assert statuses(owner_sql, tid) == before
    await nothing_counted(client, tid, base, headers)


async def test_a_worker_clock_behind_the_last_run_closes_nothing_the_next_run_found(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
) -> None:
    """Review of #269, round 3: S-r2-1 (the reviewer's probe D). The last run was stored by a
    worker whose clock ran ahead; the customer deletes one resource; the next run, on a right
    clock, finds the rest and resolves the deleted one. The daily check then read every row
    that run found as no longer found: the R7 schedule row verified and credited $5.10 a
    month (never reopened: a run reopens only expired and resolved rows), and 10 rows
    resolved "outside Cloudoptics". Now it moves nothing that run found."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    clock_ahead(owner_sql, tid)
    [(gone, ref)] = owner_sql(
        "SELECT id, resource_ref FROM recommendation WHERE tenant_id = %s "
        "AND resource_ref IS NOT NULL AND resource_ref <> "
        "(SELECT resource_ref FROM recommendation WHERE id = %s) ORDER BY rule_id, id LIMIT 1",
        str(tid),
        r7["id"],
    )
    owner_sql("UPDATE resource SET deleted_at = now() WHERE id = %s", ref)
    await engine.run_analysis(tid, now=datetime.now(UTC))
    assert status_of(owner_sql, gone) == "resolved_externally"

    before = statuses(owner_sql, tid)
    counts = await verify_at(tid, datetime.now(UTC))
    assert [counts[k] for k in ("verified", "not_verified", "resolved", "expired")] == [0] * 4
    assert statuses(owner_sql, tid) == before
    summary = (await client.get(f"{base}/summary", headers=headers)).json()
    assert (summary["verifiedCount"], summary["estimatedRealisedUsdMonth"]) == (0, 0)


# Another session waiting for an advisory lock in this test's database.
WAITING = text(
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
)


async def held_at_store(
    monkeypatch: pytest.MonkeyPatch, tid: uuid.UUID, other: Any
) -> tuple[list[int], bool, Any]:
    """One analysis run, held just before it stores: ``other`` (a coroutine) starts there and
    the run goes on once ``other`` reaches a store too, waits for a lock in the database or
    ends. Without the workspace's lock ``other`` reads what the held run has not stored yet.
    Returns the generations stored, in order, whether ``other`` waited, and its result."""
    real = engine.store
    generations: list[int] = []
    waited = False
    started: list[asyncio.Task[Any]] = []

    async def store(session, tenant_id, scored, generation, **kw):  # type: ignore[no-untyped-def]
        nonlocal waited
        generations.append(generation)
        if not started:
            started.append(asyncio.ensure_future(other))
            for _ in range(600):  # a bound against a hang only: each step ends on an event
                if len(generations) > 1 or started[0].done():
                    break
                if (await session.execute(WAITING)).scalar_one():
                    waited = True
                    break
                await asyncio.sleep(0.05)
        return await real(session, tenant_id, scored, generation, **kw)

    monkeypatch.setattr(engine, "store", store)
    await engine.run_analysis(tid, now=datetime.now(UTC))
    return generations, waited, await started[0]


async def test_two_runs_of_one_workspace_at_once_store_one_after_the_other(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review of #269, round 3 re-verify: n-r3-1. The job's run lock keeps one workspace's runs
    one at a time, except a stalled job queued again while its worker still runs: two runs
    then both read the newest run before either stores, and store the same generation. A run
    holds the workspace's lock from the start of its transaction, so the second waits for the
    first to commit and stores above it."""
    tid, _, _, _ = await schedule_world(client, login, owner_sql, world)
    newest = clock_ahead(owner_sql, tid)  # the generation comes from the newest run
    second = engine.run_analysis(tid, now=datetime.now(UTC))
    generations, waited, _ = await held_at_store(monkeypatch, tid, second)
    assert generations == [newest + 1, newest + 2]
    assert waited
    [(stored,)] = owner_sql(
        "SELECT max(generation_id) FROM recommendation WHERE tenant_id = %s", str(tid)
    )
    assert stored == newest + 2


async def test_the_daily_check_waits_for_a_run_in_progress(
    client: AsyncClient,
    login,
    owner_sql,
    world,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review of #269, round 3 re-verify: n-r3-1. The daily check writes the statuses a run
    reads (its upsert reopens by status, its own check moves rows): it holds the same
    workspace lock, so one started during a run waits for that run to commit, then reads it."""
    tid, _, _, _ = await schedule_world(client, login, owner_sql, world)
    newest = clock_ahead(owner_sql, tid)
    before = statuses(owner_sql, tid)
    generations, waited, counts = await held_at_store(
        monkeypatch, tid, verify_at(tid, datetime.now(UTC))
    )
    assert waited
    assert generations == [newest + 1]
    assert [counts[k] for k in ("verified", "not_verified", "resolved", "expired")] == [0] * 4
    assert statuses(owner_sql, tid) == before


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
