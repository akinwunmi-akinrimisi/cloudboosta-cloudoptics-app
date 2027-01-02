"""Rules R6b, R7 and R8 check the customer's fix themselves, and a workspace's own setting
change is not its fix (OWN-CHECKS, SETTINGS-FINGERPRINT; ADR-031 "Own checks and the
workspace's settings").

- R6b: the row's Extended Support lines stopped on the account's two newest complete bill
  days (both known), and none is billed on its newest day, still filling.
- R7: the scan after the row opened shows the tag the rule asks for, ``cloudoptics:schedule``,
  with a value the scheduler stack reads. Tag keys are case-sensitive in AWS, as in the stack.
  A scan older than the row, or none, says nothing (``not_scanned_since``).
- R8 (``test_own_checks_r8.py``): a Savings Plan or Reserved Instance that started after the
  row opened is active.
- Each row stores a fingerprint of the workspace settings its rule reads. A differing one is
  read as a rule change: evidence decides, otherwise ``expired`` with ``settings_changed``.
  A row stored before the fingerprint (NULL) behaves as before.
"""

import types
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
import rule_digests
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from conftest import ADMIN_URL, API_DIR, _with_db
from httpx import AsyncClient
from test_bill_rules_4c import bill, daily_verify, insert_lines, later, without_r8
from test_drift_migration import plain_owner
from test_inventory import setup, world  # noqa: F401 - fixture
from test_rule_changes import changed, nothing_counted, outcome, row, schedule_world
from test_scheduler_stack import scheduler  # noqa: F401 - fixture
from test_verification import NOW, item, verify_at

from cloudoptics.analysis import engine, registry
from cloudoptics.analysis.settings import RuleSettings
from cloudoptics.recommendations import verification
from cloudoptics.recommendations.verification import BillDay, Item
from cur_fixture import Resource as Line
from cur_fixture.generator import PROD

SCHEDULE = "07:00-20:00;MO-FR;UTC"
SCHEDULE_TAG = "cloudoptics:schedule"
R6B = "R6b_extended_support"
DONE_AT = NOW - timedelta(hours=80)


def scanned_item(rule: str, tags: dict[str, str], *, seen: datetime, **kw: Any) -> Item:
    """An R7 row opened a day before ``NOW``, its server as the scan at ``seen`` saw it."""
    i = item(rule, **kw)
    assert i.resource is not None
    resource = replace(i.resource, tags=tags, last_seen_at=seen, state="running")
    return replace(i, resource=resource, opened_at=NOW - timedelta(days=1),
                   cost_now_usd_month=73.0, estimate_usd_month=44.77)  # fmt: skip


# --- R7: the schedule tag, without a database -------------------------------------------------


def test_r7_sees_the_schedule_tag_in_a_scan_after_the_row_opened() -> None:
    check = verification.check_for("R7_schedule_ec2")
    assert check is verification.check_for("R7_schedule_rds")
    after = NOW - timedelta(hours=1)
    found = check(scanned_item("R7_schedule_ec2", {"cloudoptics:schedule": SCHEDULE}, seen=after))
    assert (found.outcome, found.code, found.at) == ("implemented", "schedule_tag_added", after)
    # 65 hours on a week of 168: 103/168 of the USD 73 is 44.76, the row's own estimate.
    assert found.estimate_usd_month == pytest.approx(44.76, abs=0.01)
    # RDS tag values cannot hold ";": the stack reads spaces too.
    spaced = {SCHEDULE_TAG: "07:00-20:00 MO-FR UTC"}
    rds = check(scanned_item("R7_schedule_rds", spaced, seen=after))
    assert rds.code == "schedule_tag_added"
    # Longer hours save less: 07:00-22:00 is 75 hours on, 93 off. Never more than the row's.
    longer = check(scanned_item("R7_schedule_ec2", {SCHEDULE_TAG: "07:00-22:00;MO-FR;UTC"},
                                seen=after))  # fmt: skip
    assert longer.estimate_usd_month == pytest.approx(73 * 93 / 168, abs=0.01)
    shorter = check(scanned_item("R7_schedule_ec2", {SCHEDULE_TAG: "09:00-17:00;MO-FR;UTC"},
                                 seen=after))  # fmt: skip
    assert shorter.estimate_usd_month == pytest.approx(44.77)
    # Overnight and listed days, as the stack reads them: 22:00-06:00 on MO,WE is 16 hours.
    night = check(scanned_item("R7_schedule_ec2", {"cloudoptics:schedule": "22:00-06:00;MO,WE;UTC"},
                               seen=after))  # fmt: skip
    assert night.estimate_usd_month == pytest.approx(44.77)


@pytest.mark.parametrize(
    ("tags", "code"),
    [
        ({}, "unchanged"),
        # AWS tag keys are case-sensitive, and the stack reads this key only.
        ({"Cloudoptics:Schedule": SCHEDULE}, "unchanged"),
        # Another scheduler's tag: the rule skips the server, Cloudoptics cannot read it.
        ({"Schedule": "office-hours"}, "unchanged"),
        ({"cloudoptics:schedule": "office hours"}, "schedule_tag_unreadable"),
        ({"cloudoptics:schedule": "07:00-20:00;MO-FR;Mars/Olympus"}, "schedule_tag_unreadable"),
        ({"cloudoptics:schedule": "07:00-07:00;MO-FR;UTC"}, "schedule_tag_unreadable"),
        ({"cloudoptics:schedule": "00:00-24:00;MO-SU;UTC"}, "schedule_tag_unreadable"),
    ],
)
def test_r7_without_the_tag_the_stack_reads_is_not_a_fix(tags: dict[str, str], code: str) -> None:
    result = verification.check_for("R7_schedule_ec2")(
        scanned_item("R7_schedule_ec2", tags, seen=NOW - timedelta(hours=1))
    )
    assert (result.outcome, result.code) == ("not_implemented", code)


def test_r7_a_scan_older_than_the_row_says_nothing() -> None:
    """The scan the rule found it in, or an older one: "couldn't check", whatever it shows."""
    check = verification.check_for("R7_schedule_ec2")
    opened = NOW - timedelta(days=1)
    for seen in (opened - timedelta(minutes=1), opened):
        tagged = scanned_item("R7_schedule_ec2", {"cloudoptics:schedule": SCHEDULE}, seen=seen)
        assert check(tagged).code == "not_scanned_since", seen
    unknown = replace(scanned_item("R7_schedule_ec2", {"cloudoptics:schedule": SCHEDULE},
                                   seen=NOW), opened_at=None)  # fmt: skip
    assert check(unknown).code == "not_scanned_since"
    gone = scanned_item("R7_schedule_ec2", {}, seen=NOW, deleted=True)
    assert check(gone).outcome == "gone"
    terminated = replace(gone, resource=replace(gone.resource, deleted_at=None,  # type: ignore[arg-type]
                                                 state="terminated"))  # fmt: skip
    assert check(terminated).outcome == "gone"


@pytest.mark.parametrize(
    "value",
    [
        SCHEDULE, "07:00-20:00 MO-FR UTC", "8:30-18:00; mo,we,fr ;UTC", "22:00-06:00;FR-MO;UTC",
        "22:00-06:00;MO,WE;UTC", "07:00-24:00;SA-SU;UTC", "00:00-24:00;MO-SU;UTC",
        "07:00-20:00;MO-FR;Africa/Lagos", "07:00-20:00;MO-FR;Mars/Olympus", "07:00-20:00;MO-XX;UTC",
        "07:00-07:00;MO-FR;UTC", "25:00-20:00;MO-FR;UTC", "07:00-20:00;MO-FR", "", None,
    ],
)  # fmt: skip
def test_r7_reads_the_tag_as_the_scheduler_stack_does(
    scheduler: types.ModuleType,  # noqa: F811
    value: str | None,
) -> None:
    """The check counts a value the stack (infra/cloudformation/scheduler/scheduler.py) reads,
    and credits the minutes of a week the stack keeps the resource stopped, minute by minute."""
    stack = scheduler.parse(value)
    share = verification.schedule_off_share(value)
    if stack is None:
        assert share is None
        return
    monday = datetime(2026, 11, 16, tzinfo=UTC)  # a week with no clock change in Lagos
    week = 7 * 24 * 60
    on = sum(stack.wants_running(monday + timedelta(minutes=m)) for m in range(week))
    assert share == Decimal(week - on) / Decimal(week)


def test_r7_decides_from_the_tag_whatever_the_rule_finds() -> None:
    after = NOW - timedelta(hours=1)
    tagged = scanned_item("R7_schedule_ec2", {"cloudoptics:schedule": SCHEDULE}, seen=after)
    bare = scanned_item("R7_schedule_ec2", {}, seen=after)
    # Open and no longer found: the tag verifies it (before: any reason it stopped being found).
    assert outcome(replace(tagged, status="new", stale=True)) == ("verified", "schedule_tag_added")
    assert outcome(replace(bare, status="new", stale=True)) == ("resolved_externally", "unchanged")
    # Marked done: the tag verifies it; without it, not verified after 72 hours, and it waits
    # for a scan that shows it (no 10-day end: the check can still see it).
    done = replace(tagged, done_at=DONE_AT, stale=True)
    assert outcome(done) == ("verified", "schedule_tag_added")
    assert outcome(changed(done)) == ("verified", "schedule_tag_added")
    waiting = changed(replace(bare, status="not_verified", done_at=NOW - timedelta(days=30),
                              stale=True))  # fmt: skip
    assert outcome(waiting) == (None, "unchanged")


# --- R6b: the bill, without a database ----------------------------------------------------------

ES = "ExtendedSupport:Yr1-Yr2:PostgreSQL11"


def billed_r6b(service: str, before: dict[str, float], complete: dict[str, float],
               newest: dict[str, float], **kw: Any) -> Item:  # fmt: skip
    days = (date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3))
    bill = tuple(BillDay(d, True, b) for d, b in zip(days, (before, complete, newest), strict=True))
    i = item("R6b_extended_support", missing=True, **kw)
    return replace(i, bill_only=True, bill=bill, current_config={"service": service})  # type: ignore[arg-type]


def test_r6b_the_extended_support_charge_stopped_on_two_full_days() -> None:
    check = verification.check_for("R6b_extended_support")
    assert "R6b_extended_support" in verification.BILLED_RULES
    stopped = check(billed_r6b("rds", {"RDS:GP2-Storage": 1}, {}, {}))
    assert (stopped.outcome, stopped.code) == ("implemented", "extended_support_not_billed")
    # Billed on a complete day, or again on the newest day, still filling: not yet.
    assert check(billed_r6b("rds", {ES: 48}, {}, {})).code == "unchanged"
    assert check(billed_r6b("rds", {}, {ES: 2}, {})).code == "unchanged"
    assert check(billed_r6b("rds", {}, {}, {ES: 4})).code == "unchanged"
    # A line whose quantity was not read still says it is billed.
    assert check(billed_r6b("rds", {}, {ES: 0.0}, {})).code == "unchanged"
    eks = "AmazonEKS-Hours:extendedSupport"
    assert check(billed_r6b("eks", {}, {eks: 24}, {})).code == "unchanged"
    # The service each row's lines are read from: its own.
    service = verification.BILLED_SERVICE["R6b_extended_support"]
    assert callable(service)
    assert service(billed_r6b("rds", {}, {}, {})) == "AmazonRDS"
    assert service(billed_r6b("eks", {}, {}, {})) == "AmazonEKS"


# --- The settings fingerprint, without a database -----------------------------------------------


def test_the_fingerprint_covers_only_the_settings_the_rule_reads() -> None:
    fp = verification.settings_fingerprint
    base = RuleSettings()
    # R4 reads the idle threshold and days, not the non-production pattern or the schedule.
    assert fp("R4_idle_ec2", base) == fp("R4_idle_ec2", replace(base, nonprod_pattern="qa"))
    assert fp("R4_idle_ec2", base) == fp("R4_idle_ec2", replace(base, schedule_start="08:00"))
    assert fp("R4_idle_ec2", base) != fp("R4_idle_ec2", replace(base, idle_cpu_percent=10.0))
    assert fp("R4_idle_ec2", base) != fp("R4_idle_ec2", replace(base, idle_days=20))
    # R7 reads the pattern, the tag keys, R4's thresholds and whether R4 is off; not another
    # rule's switch, and not the hours (they set the tag and the saving, not what is found).
    r7 = fp("R7_schedule_ec2", base)
    assert r7 != fp("R7_schedule_ec2", replace(base, nonprod_pattern="qa"))
    assert r7 != fp("R7_schedule_ec2", replace(base, nonprod_tag_keys=("team",)))
    assert r7 != fp("R7_schedule_ec2", replace(base, idle_cpu_percent=10.0))
    assert r7 != fp("R7_schedule_ec2", replace(base, disabled_rules=frozenset({"R4_idle_ec2"})))
    assert r7 == fp("R7_schedule_ec2", replace(base, disabled_rules=frozenset({"R4_idle_rds"})))
    assert r7 == fp("R7_schedule_ec2", replace(base, disabled_rules=frozenset({"R1_old_snapshot"})))
    assert r7 == fp("R7_schedule_ec2", replace(base, schedule_start="08:00", schedule_end="18:00"))
    # The tag keys are matched without case and in any order.
    keys = replace(base, nonprod_tag_keys=("Stage", "ENV", "environment"))
    assert r7 == fp("R7_schedule_ec2", keys)
    rds = replace(base, disabled_rules=frozenset({"R4_idle_rds"}))
    assert fp("R7_schedule_rds", base) != fp("R7_schedule_rds", rds)
    # A bill rule reads the ignore tag on the bill's own tags.
    assert fp("R10_idle_nat", base) != fp("R10_idle_nat", replace(base, ignore_tag="skip"))
    assert fp("R4_idle_ec2", base) == fp("R4_idle_ec2", replace(base, ignore_tag="skip"))
    # A rule that reads no setting has no fingerprint.
    assert fp("R1_unattached_ebs", base) is None
    assert fp("R8_savings_plan", base) is None


def test_the_settings_each_rule_reads_are_the_ones_the_digest_guard_sees() -> None:
    """``RULE_READS`` lists what each rule's code reads of the workspace settings, as the rule
    digest guard follows that code (tests/rule_digests.py). A rule that starts reading a
    setting without it listed fails here, and so does one listed that it no longer reads.
    R7 reads whether R4 is off, by R4's rule ID. The engine itself reads whether a rule is off
    and the ignore tag: verification reads those for every rule (``suppressed``)."""
    member = "cloudoptics.analysis.settings:RuleSettings."
    by = {"ignores": "ignore_tag"}

    def read(reached: dict[str, str]) -> set[str]:
        names = (k.removeprefix(member) for k in reached if k.startswith(member))
        return {by.get(n, n) for n in names}

    for spec in registry.all_rules():
        reached = rule_digests._rule_reach(spec)
        source = "\n".join(reached.values())
        for rule_id in spec.rule_ids:
            listed = verification.RULE_READS.get(rule_id, ())
            assert {name.partition(":")[0] for name in listed} == read(reached), rule_id
            for name in listed:
                switch = name.partition(":")[2]
                assert not switch or repr(switch) in source, (rule_id, name)
    assert set(verification.RULE_READS) <= {r for s in registry.all_rules() for r in s.rule_ids}
    assert read(rule_digests._engine_reach()) == {"disabled_rules", "ignore_tag"}


def test_a_row_without_a_fingerprint_is_read_as_before() -> None:
    """Rows stored before the column (NULL): never a settings change, so no expiry on deploy."""
    from test_rule_changes import _row

    versions = registry.rule_versions()
    settings = RuleSettings(nonprod_pattern="qa")
    old = replace_ns(
        _row("R7_schedule_ec2", versions["R7_schedule_ec2"]), settings_fingerprint=None
    )
    assert not verification._item(
        old, 2, settings, versions, registry.ENGINE_VERSION
    ).settings_changed
    then = verification.settings_fingerprint("R7_schedule_ec2", RuleSettings())
    stamped = replace_ns(old, settings_fingerprint=then)
    assert verification._item(
        stamped, 2, settings, versions, registry.ENGINE_VERSION
    ).settings_changed
    same = verification._item(stamped, 2, RuleSettings(), versions, registry.ENGINE_VERSION)
    assert not same.settings_changed and not same.rule_changed


def replace_ns(ns: Any, **kw: Any) -> Any:
    out = type(ns)(**vars(ns))
    for k, v in kw.items():
        setattr(out, k, v)
    return out


def test_a_settings_change_is_decided_like_a_rule_change() -> None:
    def moved(i: Item) -> Item:
        return replace(i, settings_changed=True)

    # Open, no longer found, nothing seen: expired with its own reason.
    plain = item("R99_future", status="new", stale=True)
    assert outcome(plain) == ("verified", "rule_no_longer_applies")
    assert outcome(moved(plain)) == ("expired", "settings_changed")
    # Evidence still decides.
    gone = moved(item("R99_future", status="new", stale=True, deleted=True))
    assert outcome(gone) == ("resolved_externally", "resource_gone")
    stopped = moved(item("R4_idle_ec2", status="new", stale=True, state="stopped"))
    assert outcome(stopped) == ("verified", "instance_stopped")
    # Still found by the latest run: it waits for a run under the new settings.
    assert outcome(moved(item("R99_future", status="new"))) == (None, "unchanged")
    # Marked done, a rule without a check of its own: not verified, then expired after 10 days.
    done = moved(item("R99_future", done_at=DONE_AT, stale=True))
    assert outcome(done) == ("not_verified", "settings_changed")
    late = replace(done, status="not_verified", done_at=NOW - verification.RULE_CHANGED_FOR)
    assert outcome(late) == ("expired", "settings_changed")
    # A rule change and a settings change: the rule change is the reason given.
    assert outcome(changed(moved(plain))) == ("expired", "rule_changed")


def test_the_words_for_the_new_codes() -> None:
    i = replace(item("R99_future", status="new", stale=True), settings_changed=True)
    note = verification._note(i, verification.SETTINGS_CHANGED, "expired")
    assert note == verification.EXPIRED_SAID["settings_changed"]
    assert "settings" in note and "not counted" in note and "opens again" in note
    done = replace(i, status="not_verified", done_at=DONE_AT)
    assert verification._note(done, verification.SETTINGS_CHANGED, "expired") == (
        verification.DONE_EXPIRED_SAID["settings_changed"])  # fmt: skip
    nv = verification._note(replace(i, status="done", done_at=DONE_AT),
                            verification.SETTINGS_CHANGED, "not_verified")  # fmt: skip
    assert nv == verification.NOT_VERIFIED_SAID["settings_changed"] and "10 days" in nv
    for code in ("extended_support_not_billed", "schedule_tag_added", "schedule_tag_unreadable",
                 "not_scanned_since", "settings_changed"):  # fmt: skip
        assert code in verification.SAID, code
    # n-r1-3: a rule that can see the fix says so when it is not verified yet.
    assert "credited once" in verification.NOT_VERIFIED_SAID["schedule_tag_unreadable"]


# --- Against the database, on the job's own path -------------------------------------------------


def tag(owner_sql: Any, tid: uuid.UUID, tags: str, seen: str = "now()") -> None:
    """The server as a scan saw it: these tags, scanned at ``seen`` (SQL)."""
    owner_sql(
        f"UPDATE resource SET tags = %s::jsonb, last_seen_at = {seen} "  # noqa: S608 - test SQL
        "WHERE resource_id = 'i-eu-west-1-1' AND tenant_id = %s",
        tags,
        str(tid),
    )


def checked(owner_sql: Any, rec_id: str) -> tuple[Any, ...]:
    return tuple(owner_sql(
        "SELECT status, verification->>'check', (verification->>'estimateUsdMonth')::numeric, "
        "savings_usd_month FROM recommendation WHERE id = %s", rec_id)[0])  # fmt: skip


async def test_r7_tagged_after_it_was_found_is_verified_by_the_run(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
) -> None:
    """The customer tags the server as the row says, without marking it done. The next scan
    shows the tag, the rule no longer finds the server (it is scheduled), and the run's own
    check verifies the row from the tag, with the row's estimate."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    [(value,)] = owner_sql("SELECT recommended_config->>'schedule' FROM recommendation "
                           "WHERE id = %s", r7["id"])  # fmt: skip
    tag(owner_sql, tid, f'{{"Environment": "staging", "cloudoptics:schedule": "{value}"}}')
    result = await engine.run_analysis(tid, now=datetime.now(UTC))
    assert result["verified"] == 1
    status, check, estimate, savings = checked(owner_sql, r7["id"])
    assert (status, check) == ("verified", "schedule_tag_added")
    assert float(estimate) == pytest.approx(float(savings), abs=0.01)
    events = (await client.get(f"{base}/{r7['id']}/events", headers=headers)).json()
    assert events[-1]["body"] == (
        "Cloudoptics found the change was made without being marked done. "
        + verification.SAID["schedule_tag_added"]
    )


@pytest.mark.parametrize(
    "case", ["old_snapshot", "other_case_key", "unreadable_value", "marked_done_old_snapshot"]
)
async def test_r7_no_longer_found_without_the_tag_is_not_verified(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
    case: str,
) -> None:
    """Before, R7 had no check of its own: any reason the rule stopped finding the server was
    verified and credited its estimate. Now only the tag the stack reads, in a scan after the
    row opened, counts. ``old_snapshot``: the tag in a scan from before the row (couldn't
    check). ``other_case_key``: ``Cloudoptics:Schedule``, a key the stack does not read (AWS
    tag keys are case-sensitive). ``unreadable_value``: a value the stack cannot read."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    opened = "(SELECT first_detected_at - interval '1 minute' FROM recommendation WHERE id = '%s')"
    if case == "marked_done_old_snapshot":
        r = await client.patch(f"{base}/{r7['id']}", json={"status": "done"}, headers=headers)
        assert r.status_code == 200, r.text
    tags, seen = {
        "old_snapshot": ('{"cloudoptics:schedule": "07:00-20:00;MO-FR;UTC"}', opened % r7["id"]),
        "marked_done_old_snapshot": ('{"cloudoptics:schedule": "07:00-20:00;MO-FR;UTC"}',
                                     opened % r7["id"]),
        "other_case_key": ('{"Environment": "staging", "Cloudoptics:Schedule": '
                           '"07:00-20:00;MO-FR;UTC"}', "now()"),
        "unreadable_value": ('{"Environment": "staging", "cloudoptics:schedule": "weekdays"}',
                             "now()"),
    }[case]  # fmt: skip
    tag(owner_sql, tid, tags, seen)
    result = await engine.run_analysis(tid, now=datetime.now(UTC))
    assert result["verified"] == 0
    expected = {
        "old_snapshot": ("resolved_externally", "not_scanned_since"),
        "marked_done_old_snapshot": ("done", "not_scanned_since"),
        "other_case_key": ("resolved_externally", "unchanged"),
        "unreadable_value": ("resolved_externally", "schedule_tag_unreadable"),
    }[case]
    assert checked(owner_sql, r7["id"])[:2] == expected
    if expected[0] != "done":
        await nothing_counted(client, tid, base, headers)


async def test_r7_marked_done_is_verified_once_a_scan_shows_the_tag(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
) -> None:
    """Marked done four days ago, still untagged in the scans since: not verified. The tag
    comes later: the daily check verifies it, whatever the rule finds."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    r = await client.patch(f"{base}/{r7['id']}", json={"status": "done"}, headers=headers)
    assert r.status_code == 200, r.text
    owner_sql("UPDATE recommendation SET done_at = now() - interval '4 days' WHERE id = %s",
              r7["id"])  # fmt: skip
    tag(owner_sql, tid, '{"Environment": "staging"}')
    await verify_at(tid, datetime.now(UTC))
    assert checked(owner_sql, r7["id"])[:2] == ("not_verified", "unchanged")
    tag(
        owner_sql,
        tid,
        '{"Environment": "staging", "cloudoptics:schedule": "07:00-20:00;MO-FR;UTC"}',
    )
    await verify_at(tid, datetime.now(UTC))
    status, check, estimate, savings = checked(owner_sql, r7["id"])
    assert (status, check) == ("verified", "schedule_tag_added")
    assert float(estimate) == pytest.approx(float(savings), abs=0.01)


# R6b on the stored bill: an RDS database in Extended Support in eu-west-1, and an EKS cluster
# still in it, each billed through September; other EC2 hours in the Region every day, so
# each bill day is known.
DB_ARN = f"arn:aws:rds:eu-west-1:{PROD[0]}:db:legacy"
EKS_ARN = f"arn:aws:eks:eu-west-1:{PROD[0]}:cluster/payments"


def support() -> Line:
    return Line("es", PROD, "eu-west-1", "", "AmazonRDS", f"EU-{ES}", "CreateDBInstance", DB_ARN,
                "vCPU-Hours", 0.1, 48)  # fmt: skip


def eks_support() -> Line:
    return Line("eks", PROD, "eu-west-1", "", "AmazonEKS", "EU-AmazonEKS-Hours:extendedSupport",
                "CreateOperation", EKS_ARN, "Hours", 0.5, 24)  # fmt: skip


def hours() -> Line:
    return Line("box", PROD, "eu-west-1", "eu-west-1a", "AmazonEC2", "EU-BoxUsage:t3.micro",
                "RunInstances", "i-0eu00000000000001", "Hrs", 0.0114, 24)  # fmt: skip


def r6b_rows(owner_sql: Any, tenant: str) -> dict[str, tuple[str, str | None]]:
    rows = owner_sql("SELECT resource_id, status, verification->>'check' FROM recommendation "
                     "WHERE tenant_id = %s AND rule_id = %s", tenant, R6B)  # fmt: skip
    return {rid: (status, check) for rid, status, check in rows}


@pytest.mark.parametrize(
    "case", ["stopped", "billed_on_a_complete_day", "billed_on_the_newest_day"]
)
async def test_r6b_is_verified_when_the_bill_stops_on_two_full_days(
    client: AsyncClient, login: Any, owner_sql: Any, case: str
) -> None:
    """The database is upgraded on 30 Sep; the cluster is not. The bill reaches 3 Oct, still
    filling, so 1 and 2 Oct are the two newest complete days. ``stopped``: no Extended
    Support line for the database on 1 to 3 Oct: verified by the daily check, the cluster not
    (its lines are AmazonEKS ones). ``billed_on_a_complete_day``: billed on 1 Oct, so 2 and 3
    Oct alone would read as stopped, but 3 Oct is still filling: not yet.
    ``billed_on_the_newest_day``: billed again on 3 Oct: still running."""
    tenant, connection = await without_r8(client, login, owner_sql)
    sept = bill(support(), eks_support(), hours())
    insert_lines(owner_sql, tenant, connection, sept)
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 1, 6, tzinfo=UTC))
    assert r6b_rows(owner_sql, tenant) == {"legacy": ("new", None), "payments": ("new", None)}
    db = [x for x in sept if x.resource_id == DB_ARN]
    rest = [x for x in sept if x.resource_id != DB_ARN]
    more = later(rest, (1, 2, 3))
    if case == "billed_on_a_complete_day":
        more += later(db, (1,))
    elif case == "billed_on_the_newest_day":
        more += later(db, (3,))
    insert_lines(owner_sql, tenant, connection, more)
    await daily_verify(tenant, datetime(2026, 10, 3, 12, tzinfo=UTC))
    expected = {
        "stopped": ("verified", "extended_support_not_billed"),
        "billed_on_a_complete_day": ("new", None),
        "billed_on_the_newest_day": ("new", None),
    }[case]
    assert r6b_rows(owner_sql, tenant) == {"legacy": expected, "payments": ("new", None)}


# --- The settings fingerprint, on the job's own path ----------------------------------------------


def fingerprint_of(owner_sql: Any, rec_id: str) -> str | None:
    value = owner_sql("SELECT settings_fingerprint FROM recommendation WHERE id = %s", rec_id)
    return value[0][0]  # type: ignore[no-any-return]


async def put_settings(client: AsyncClient, tid: uuid.UUID, headers: Any, **body: Any) -> None:
    """Save the workspace's rule settings; saving re-runs the rules straight away."""
    r = await client.put(f"/v1/tenants/{tid}/rule-settings", json=body, headers=headers)
    assert r.status_code == 200, r.text


async def test_a_workspace_setting_change_is_not_its_fix(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
) -> None:
    """The workspace narrows its non-production pattern so the staging server no longer
    counts. Before, the row R7 no longer found was verified and credited its estimate. It
    expires now, with its own words, and nothing is counted. Put back, the rule finds the
    server again and the run opens the row again."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    first = fingerprint_of(owner_sql, r7["id"])
    assert first == verification.settings_fingerprint("R7_schedule_ec2", RuleSettings())
    await put_settings(client, tid, headers, nonprodPattern="^qa$")
    status, check, _, _ = checked(owner_sql, r7["id"])
    assert (status, check) == ("expired", "settings_changed")
    events = (await client.get(f"{base}/{r7['id']}/events", headers=headers)).json()
    assert (events[-1]["toStatus"], events[-1]["body"]) == (
        "expired", verification.EXPIRED_SAID["settings_changed"])  # fmt: skip
    await nothing_counted(client, tid, base, headers)

    await put_settings(client, tid, headers)  # the defaults again
    assert row(owner_sql, r7["id"])[:2] == ("new", None)
    assert fingerprint_of(owner_sql, r7["id"]) == first


async def test_a_run_stamps_each_row_with_the_settings_it_ran_under(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
) -> None:
    """The workspace raises its idle days: the busy server is still found, so its row stays
    open, stamped with the settings of that run."""
    tid, headers, _, r7 = await schedule_world(client, login, owner_sql, world)
    await put_settings(client, tid, headers, idleDays=21)
    assert checked(owner_sql, r7["id"])[:2] == ("new", None)
    now = fingerprint_of(owner_sql, r7["id"])
    assert now == verification.settings_fingerprint("R7_schedule_ec2", RuleSettings(idle_days=21))
    assert now != verification.settings_fingerprint("R7_schedule_ec2", RuleSettings())


async def test_a_setting_change_with_the_fix_seen_is_still_verified(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
) -> None:
    """The evidence decides: tagged after the row opened, then the pattern narrowed."""
    tid, headers, _, r7 = await schedule_world(client, login, owner_sql, world)
    tag(
        owner_sql,
        tid,
        '{"Environment": "staging", "cloudoptics:schedule": "07:00-20:00;MO-FR;UTC"}',
    )
    await put_settings(client, tid, headers, nonprodPattern="^qa$")
    assert checked(owner_sql, r7["id"])[:2] == ("verified", "schedule_tag_added")


async def test_a_row_stored_before_the_fingerprint_is_read_as_before(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
) -> None:
    """A row from before migration 0100 has no fingerprint: a later settings change is not
    read as one (no expiry on deploy). It is decided as any row no longer found: R7's own
    check sees no tag in a scan after the row, so couldn't check, resolved outside
    Cloudoptics and credited only from the bills."""
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    owner_sql("UPDATE recommendation SET settings_fingerprint = NULL WHERE tenant_id = %s",
              str(tid))  # fmt: skip
    # The deploy's first run, settings unchanged: every row it finds is stamped, none moves.
    result = await engine.run_analysis(tid, now=datetime.now(UTC))
    assert result["expired"] == 0 and result["verified"] == 0
    assert fingerprint_of(owner_sql, r7["id"]) is not None
    # A row the runs stopped finding before the deploy, still open, settings changed since.
    owner_sql("UPDATE recommendation SET settings_fingerprint = NULL WHERE id = %s", r7["id"])
    await put_settings(client, tid, headers, nonprodPattern="^qa$")
    assert checked(owner_sql, r7["id"])[:2] == ("resolved_externally", "not_scanned_since")
    await nothing_counted(client, tid, base, headers)


async def test_a_setting_the_rule_does_not_read_is_not_a_settings_change(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
) -> None:
    """The server is stopped (the rule schedules running servers only) and the workspace
    turns R1 off and moves its office hours. R7 reads neither to decide what it finds, so the
    row is decided as without them: resolved outside Cloudoptics, not expired."""
    tid, headers, _, r7 = await schedule_world(client, login, owner_sql, world)
    owner_sql("UPDATE resource SET state = 'stopped', last_seen_at = now() "
              "WHERE resource_id = 'i-eu-west-1-1' AND tenant_id = %s", str(tid))  # fmt: skip
    await put_settings(client, tid, headers, disabledRules=["R1_unattached_ebs"],
                       scheduleStart="08:00", scheduleEnd="18:00")  # fmt: skip
    assert checked(owner_sql, r7["id"])[:2] == ("resolved_externally", "unchanged")


async def test_marked_done_and_the_settings_changed_a_rule_without_its_own_check_expires(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    world: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R7 with its check taken out stands for the rules without one (GCP, Azure,
    DigitalOcean). Marked done, then the pattern narrowed: not verified with its words, then
    expired 10 days after it was marked done, never credited. The daily check in between
    keeps the reason."""
    monkeypatch.delitem(verification.CHECKS, "R7_schedule_ec2", raising=False)
    tid, headers, base, r7 = await schedule_world(client, login, owner_sql, world)
    r = await client.patch(f"{base}/{r7['id']}", json={"status": "done"}, headers=headers)
    assert r.status_code == 200, r.text
    owner_sql("UPDATE recommendation SET done_at = now() - interval '4 days' WHERE id = %s",
              r7["id"])  # fmt: skip
    await put_settings(client, tid, headers, nonprodPattern="^qa$")
    assert checked(owner_sql, r7["id"])[:2] == ("not_verified", "settings_changed")
    events = (await client.get(f"{base}/{r7['id']}/events", headers=headers)).json()
    assert events[-1]["body"] == verification.NOT_VERIFIED_SAID["settings_changed"]
    await verify_at(tid, datetime.now(UTC))
    assert checked(owner_sql, r7["id"])[:2] == ("not_verified", "settings_changed")
    owner_sql("UPDATE recommendation SET done_at = now() - interval '10 days' WHERE id = %s",
              r7["id"])  # fmt: skip
    await verify_at(tid, datetime.now(UTC))
    assert checked(owner_sql, r7["id"])[:2] == ("expired", "settings_changed")
    events = (await client.get(f"{base}/{r7['id']}/events", headers=headers)).json()
    assert events[-1]["body"] == verification.DONE_EXPIRED_SAID["settings_changed"]
    await nothing_counted(client, tid, base, headers)


# --- Migration 0100 --------------------------------------------------------------------------


def _fingerprint_column(conn: psycopg.Connection[Any]) -> tuple[Any, ...]:
    return tuple(conn.execute(
        "SELECT (SELECT data_type || ' ' || is_nullable || ' ' || coalesce(column_default, '-') "
        " FROM information_schema.columns WHERE table_name = 'recommendation' "
        " AND column_name = 'settings_fingerprint'), "
        "(SELECT relrowsecurity AND relforcerowsecurity FROM pg_class "
        " WHERE relname = 'recommendation'), "
        "has_table_privilege('cloudoptics_app', 'recommendation', 'SELECT, INSERT, UPDATE'), "
        "(SELECT version_num FROM alembic_version)").fetchone() or ())  # fmt: skip


def test_0100_round_trip_as_a_plain_owner() -> None:
    """A nullable text column with no default (no rewrite, no backfill): row level security
    and the app role's grants are the table's, as before. Down and up again."""
    script = ScriptDirectory.from_config(Config(str(API_DIR / "alembic.ini")))
    assert len(script.get_heads()) == 1, script.get_heads()
    revision = script.get_revision("0100")
    assert revision is not None and isinstance(revision.down_revision, str)
    before = revision.down_revision
    with plain_owner(before) as (cfg, name):
        command.upgrade(cfg, "0100")
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            up = _fingerprint_column(conn)
            assert up == ("text YES -", True, True, "0100")
            command.downgrade(cfg, before)
            assert _fingerprint_column(conn) == (None, True, True, before)
            command.upgrade(cfg, "0100")
            assert _fingerprint_column(conn) == up
