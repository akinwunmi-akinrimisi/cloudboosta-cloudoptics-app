"""Verification and realised savings (WBS AN-16, PRD US-5.1/5.2, FR-REC-07).

After each analysis run (so after each inventory scan) and once a day, every recommendation
that is open, marked done or not verified is checked against the resource as the latest
scan saw it:

- A per-rule check (``CHECKS``) says whether the recommended change was made: the volume or
  snapshot is gone (R1), the address released or the load balancer deleted (R2), the volume
  is gp3 (R3), the server or database stopped or removed (R4), the server has the
  recommended type (R5/R6), a scan after the row opened shows the schedule tag the
  scheduler stack reads (R7), the Extended Support charge stopped on the bill (R6b), an
  active Savings Plan or Reserved Instance bought after the row opened (R8; OWN-CHECKS).
  Rules without a check of their own (``default_check``: the GCP, Azure and DigitalOcean
  rules) count the resource gone, or the rule no longer finding it, as done, but only while
  the rule is the one that found it, under the settings it found it under (next
  paragraphs).
- A rule changed since it found the row (``Item.rule_changed``: the row's stored
  ``rule_version`` is not the rule's current one, ``registry.rule_versions``; the rule is no
  longer registered; or another version of the shared engine path stored it,
  ``registry.ENGINE_VERSION``) is not evidence of anything: the changed rule no longer
  finding it says the rule changed, not the resource. Only evidence decides such a row: the
  resource gone, the rule's own check seeing the change, the bill showing the charge stopped
  (``check_item`` runs the check as if the rule still found it). Open and no evidence:
  ``expired`` with check ``rule_changed``, never credited, reopened (stamped with the new
  version) if the changed rule finds it again; open and its own check sees the resource gone
  (a terminated server): ``resolved_externally``, as with the rule unchanged. Marked done,
  with a check of its own or a bill check: ``not_verified`` after 72 hours as any
  unconfirmed fix, which that check can still verify later. Marked done, without one
  (the other clouds' rules): the rule cannot confirm it, so ``not_verified`` after 72 hours
  with check ``rule_changed`` and words that say so, and ``expired`` (never credited) 10
  days after it was marked done unless the resource is removed first (``RULE_CHANGED_FOR``;
  RULE-FIX-VERIFY, review of #269, round 1: S1).
- A workspace setting the rule reads changed since the rule stored the row
  (``Item.settings_changed``: the row's ``settings_fingerprint``, stamped by each run that
  finds it, is not the one of the settings now; ``RULE_READS``) is read the same way, with
  check ``settings_changed``: the workspace's own change is not its fix. A row stored before
  the fingerprint (NULL) is decided as before (SETTINGS-FINGERPRINT).
- Marked done and confirmed (or the resource is gone): ``verified``. Open and the change
  is seen (the fix was made without being marked done): ``verified`` too, and credited.
  Marked done but still unchanged on a scan 72 hours later: ``not_verified`` (a later scan
  can still verify it, except under a changed rule with no check of its own: above).
- Open and the resource gone, or no longer found by the rule without the change being
  seen: ``resolved_externally`` (FR-REC-07). It counts as realised savings only if the
  resource's own bills show the cost drop.
- Rules found from the bill whose fix shows on the bill (``BILLED_RULES``: R3b, R6b, R10,
  R14, R15, and the second set, ADR-031: R3c, R16, R17, R19, R20, R22) are checked against the
  resource's bill lines, of the rule's own service, on the two newest complete bill days of
  its account (``newest_bill_days``, as the rules): done only when the very charge stopped
  on both (the NAT gateway or endpoint hours, the io1/io2 IOPS with gp3 billed instead, the
  bucket's data moved into S3 Standard), both days are known (the account has bill lines in
  the Region that day: a missing day is a late bill, not a stop; for R19, no day of a bill
  month in which the account bills Kinesis On-demand Advantage, which bills no stream-hours,
  nor of the month after unless it bills stream-hours, and the check then says so: review
  of #235, round 2: S-r2-1; rounds 3 and 5) and the newest day, still filling, shows no
  hours or IOPS (review of #224, round 3: B1, B2, S2).
  The S3 move counts only on bill days up to 10 days after the row was marked done (72
  hours, then 7 more): S3 Standard also grows from the bucket's other writes, so later a
  deleted class could pass for a moved one (review of #224, round 4: S-r4-1).
  A Region with no other bill lines is never known, so such a fix shows as expired, never
  as verified (fails safe). A rule that stops finding one for another reason (the resource
  got busier, newer than the window, or its IOPS went up) is no fix: the row is
  ``expired``, and the next run reopens it if the rule finds it again (review of #224,
  round 2: S1). R8, an offer gone without a purchase, expires the same way
  (``COMMITMENT_RULES``; defect shape 41).

Realised savings (``measure``): once the bills cover 7 days after the change, the
resource's average daily cost in the 30 days before the change day against the days after
it (up to 30), normalised to 30 days. The resource's cost comes from the CUR's resource IDs
(``cost_resource_daily``); when the bills do not show the resource, a verified
recommendation is credited its estimate, labelled ``estimate``. Until the 7 days are in,
the app shows the estimate as "estimated realised savings".

Each change is a timeline event without an actor (Cloudoptics) and an audit entry by the
system.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.analysis import registry
from cloudoptics.analysis.billing import bare_usage_type, complete_day, newest_bill_days
from cloudoptics.analysis.registry import rule_versions
from cloudoptics.analysis.schedule import SCHEDULE_TAG
from cloudoptics.analysis.services import (
    _CVPN_HOURS,
    _DDB_STORAGE,
    _EXTENDED_HOURS,
    _IO1_IOPS,
    _PROVISIONED,
    _RESERVED,
    _SHARD_HOURS,
    _STREAM_HOURS,
    _UNUSED,
    lambda_function,
    on_demand_advantage,
)
from cloudoptics.analysis.settings import RuleSettings, load_rule_settings
from cloudoptics.analysis.storage import _IA_CLASSES, _IA_STORAGE, _RDS_IOPS
from cloudoptics.audit import log as audit
from cloudoptics.platform.ids import uuid7
from cloudoptics.providers.naming import provider_label

OPEN = ("new", "assigned", "in_progress")
CHECKED = ("done", "not_verified")
VERIFY_WITHIN = timedelta(hours=72)
# Marked done, and the rule changed since it found the row, and the rule has no check of its
# own: no later scan can confirm it, so it ends ``expired`` this long after it was marked done
# instead of staying ``not_verified`` for good. The 72 hours and then 7 more days: the
# longest this module waits for later evidence (``GROWTH_READ_FOR``: a late copy run or a gap
# in bill delivery), so a removal the scans see late still verifies it (review of #269,
# round 1: S1).
RULE_CHANGED_FOR = timedelta(days=10)
MIN_AFTER_DAYS = 7
WINDOW_DAYS = 30
# Measurements stop once the window after the change is full, or this long after it.
MEASURE_FOR = timedelta(days=90)

Outcome = Literal["implemented", "gone", "not_implemented"]
SYSTEM = audit.Actor(type="system")


@dataclass(frozen=True)
class Observed:
    """The resource as the latest scan saw it."""

    resource_type: str
    state: str | None
    config: dict[str, Any]
    tags: dict[str, str]
    arn: str | None
    state_since: datetime
    last_seen_at: datetime
    deleted_at: datetime | None


@dataclass(frozen=True)
class BillDay:
    """A resource's bill on one day, as a check from the bill reads it."""

    day: date
    # The account has bill lines in the row's Region that day. Without any, the day's bill
    # is missing (late, or not loaded) and a charge absent from it says nothing (review of
    # #224, round 3: B1). Nor does it on a day the account bills in a mode with no such
    # charge (``ACCOUNT_MODE``: R19 under On-demand Advantage).
    known: bool
    # The resource's lines of the rule's own service: bare usage type -> quantity.
    billed: dict[str, float]
    # The check code of the account mode the day is billed in (``ACCOUNT_MODE``), if any:
    # the day is then not known, and the check says why (review of #235, round 3: N-r3-1).
    mode: str | None = None


@dataclass(frozen=True)
class Bought:
    """A Savings Plan or Reserved Instance of the payer, as the newest read of its commitments
    listed it (``commitment``: DescribeSavingsPlans, DescribeReservedInstances). R8's check."""

    kind: str  # savings_plan, ec2_reserved or rds_reserved
    # A plan's type (Compute, EC2Instance, SageMaker, Database), a reservation's class.
    plan_type: str | None
    state: str | None
    # A plan's hourly commitment; a reservation's hourly charges (recurring and usage).
    hourly_usd: float | None
    upfront_usd: float | None
    term_months: int | None
    starts_at: datetime | None


@dataclass(frozen=True)
class Item:
    id: uuid.UUID
    rule_id: str
    status: str
    account_id: str
    resource_id: str
    current_config: dict[str, Any]
    recommended_config: dict[str, Any]
    cost_now_usd_month: float
    estimate_usd_month: float
    fix: dict[str, Any]
    done_at: datetime | None
    # The rule no longer finds it: read straight after an analysis run, and by the daily check
    # for a row whose rule changed only (``verify``).
    stale: bool
    # The rule is off or the resource is tagged to be ignored: that it is no longer found
    # says nothing about a fix.
    suppressed: bool
    resource: Observed | None
    baseline: dict[str, Any] = field(default_factory=dict)
    # Found from the bill alone (R6b, R10) or not tied to one resource (R8): there is no
    # inventory resource to watch, so only the rule no longer finding it shows the fix.
    bill_only: bool = False
    # The recommendation's cloud, for the note ("Checked in Azure.").
    provider: str = "aws"
    region_id: str = ""
    # BILLED_RULES only: the resource's bill on the two newest complete bill days of its
    # account and on its newest day, still filling, oldest first. None when the account has
    # no bill.
    bill: tuple[BillDay, BillDay, BillDay] | None = None
    # The rule running now is not the one that found the row: its stored ``rule_version``
    # differs from the rule's current one (older: the rule was fixed since; newer: rolled
    # back), the rule is no longer registered, or another version of the engine path stored
    # it (``engine_version``). That the rule no longer finds it then says nothing about a fix
    # (``check_item``; RULE-FIX-VERIFY).
    rule_changed: bool = False
    # The workspace changed a setting the rule reads since the rule last stored the row: the
    # row's ``settings_fingerprint`` is not the one of the settings now
    # (``settings_fingerprint``). Read as a rule change. A row stored before the fingerprint
    # (NULL) never reads so: it is decided as before (SETTINGS-FINGERPRINT).
    settings_changed: bool = False
    # When the rule first found the row (``first_detected_at``; a reopen keeps it). A check
    # that reads a scan or a purchase counts only what came after it (R7, R8); unknown:
    # nothing counts.
    opened_at: datetime | None = None
    # R8 only: the payer's Savings Plans and Reserved Instances its newest reads listed, and
    # when its newest read started if that read listed them all (None: not read in full).
    commitments: tuple[Bought, ...] = ()
    commitments_read_at: datetime | None = None

    @property
    def gone(self) -> bool:
        if self.bill_only:
            return False
        return self.resource is None or self.resource.deleted_at is not None

    @property
    def gone_at(self) -> datetime | None:
        return self.resource.deleted_at if self.resource is not None else None


@dataclass(frozen=True)
class Check:
    outcome: Outcome
    # What was seen, for the timeline: volume_deleted, instance_type_changed, ...
    code: str
    # When the change was seen, if the scans tell.
    at: datetime | None = None
    # A smaller saving than the recommendation's (for example archiving, not deleting).
    estimate_usd_month: float | None = None


CheckFn = Callable[[Item], Check]
CHECKS: dict[str, CheckFn] = {}

UNCHANGED = Check("not_implemented", "unchanged")
# No evidence of a fix, and the rule changed since it found the row: open and no longer found,
# or marked done and the rule has no check of its own, so nothing but a removal can confirm it.
RULE_CHANGED = Check("not_implemented", "rule_changed")
# The same, when the workspace changed a setting the rule reads (``settings_fingerprint``).
SETTINGS_CHANGED = Check("not_implemented", "settings_changed")
# Couldn't check: no scan since the row opened shows the resource (R7).
NOT_SCANNED_SINCE = Check("not_implemented", "not_scanned_since")


def _usd(amount: Decimal) -> float:
    """A monthly amount, rounded once, to the 6 places the rows store."""
    return float(amount.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))


# --- The workspace settings each rule reads ----------------------------------------------

_IDLE_READS = ("idle_cpu_percent", "idle_days")
_BILL_READS = ("ignore_tag",)
# The settings (``analysis.settings.RuleSettings``) each rule reads to decide what it finds,
# so that a row can tell the workspace's own setting change from a fix: the rule digest
# guard's list of what each rule reads (tests/rule_digests.py), kept equal to it by
# test_own_checks.py. ``ignores`` reads ``ignore_tag`` (the bill rules read it on the bill's
# tags); R7 reads ``disabled_rules`` only to ask whether R4 is off (``schedule._idle``), so it
# reads that one entry. Whether a rule is off, and the ignore tag on a scanned resource, the
# engine reads for every rule: verification reads those as ``suppressed``. A rule reading
# none has no fingerprint (R8 nets the open R4-R7 rows, not settings, and checks the
# purchase itself). Schedule hours and the time zone set R7's tag value and saving, not
# what it finds.
RULE_READS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(
        ("R4_idle_ec2", "R4_idle_rds", "R5_rightsize_ec2", "GCP1_idle_vm", "DO4_idle_droplet",
         "AZ5_underused_vm"),
        _IDLE_READS,
    ),
    "R7_schedule_ec2": ("disabled_rules:R4_idle_ec2", *_IDLE_READS, "nonprod_pattern",
                        "nonprod_tag_keys"),
    "R7_schedule_rds": ("disabled_rules:R4_idle_rds", *_IDLE_READS, "nonprod_pattern",
                        "nonprod_tag_keys"),
    **dict.fromkeys(
        ("R6b_extended_support", "R10_idle_nat", "R15_idle_vpc_endpoint", "R3b_rds_piops_gp3",
         "R14_s3_ia_reads", "R14_s3_int_frequent", "R3c_ebs_io1_gp3", "R17_dynamodb_standard_ia",
         "R19_idle_kinesis_stream", "R20_idle_client_vpn", "R22_unused_capacity_reservation",
         "R16_lambda_provisioned_idle"),
        _BILL_READS,
    ),
}  # fmt: skip


def settings_fingerprint(rule_id: str, settings: RuleSettings) -> str | None:
    """A digest of the settings ``rule_id`` reads (``RULE_READS``), as the rule reads them:
    tag keys without case and in any order, one rule's switch as on or off. Stored on the row
    each time the rule stores it (``analysis.engine``); None for a rule that reads none."""
    reads = RULE_READS.get(rule_id)
    if not reads:
        return None
    values: dict[str, Any] = {}
    for name in reads:
        attr, _, rule = name.partition(":")
        value = getattr(settings, attr)
        if rule:
            value = rule in value
        elif attr == "nonprod_tag_keys":
            value = sorted({key.lower() for key in value})
        elif attr == "ignore_tag":
            value = value.lower()
        values[name] = value
    blob = json.dumps(values, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def check(*rule_ids: str) -> Callable[[CheckFn], CheckFn]:
    """Register the check for these rules."""

    def register(fn: CheckFn) -> CheckFn:
        for rule_id in rule_ids:
            CHECKS[rule_id] = fn
        return fn

    return register


def default_check(item: Item) -> Check:
    """Rules without a check of their own: gone, or no longer found by the rule."""
    if item.gone:
        return Check("implemented", "resource_gone", item.gone_at)
    if item.stale and not item.suppressed and item.resource is not None:
        return Check("implemented", "rule_no_longer_applies", item.resource.last_seen_at)
    if item.stale and not item.suppressed and item.bill_only:
        # The bills no longer show the charge (the rules treat it as already fixed).
        return Check("implemented", "rule_no_longer_applies")
    return UNCHANGED


def check_for(rule_id: str) -> CheckFn:
    return CHECKS.get(rule_id, default_check)


def check_item(item: Item) -> Check:
    """The item's check. When its rule changed since it found the item, the check runs as if
    the rule still found it, so only evidence counts (the resource gone, the change seen,
    the bill): never ``rule_no_longer_applies``. Without evidence, ``RULE_CHANGED`` once the
    latest run no longer found the item (``stale``): open (``decide`` expires it), or marked
    done and its rule has no check of its own, which nothing but a removal can then confirm
    (``decide`` ends it after ``RULE_CHANGED_FOR``). After that run and in the daily check
    alike, so its words hold. A row the latest run still found was found by the old version,
    which shows nothing about the new one: it waits for a run under the new version (review
    of #269, round 2: S-r1-1). A setting of the workspace changed since (``settings_changed``)
    is read the same way, with its own reason, ``SETTINGS_CHANGED`` (the rule's change is
    given when both changed)."""
    check_fn = check_for(item.rule_id)
    if not (item.rule_changed or item.settings_changed):
        return check_fn(item)
    result = check_fn(replace(item, stale=False))
    if result.outcome != "not_implemented":
        return result
    reason = RULE_CHANGED if item.rule_changed else SETTINGS_CHANGED
    if item.status in OPEN and item.stale:
        return reason
    if item.status in CHECKED and item.stale and check_fn is default_check:
        return reason
    return result


# --- Checks from the bill ----------------------------------------------------------------

BillCheckFn = Callable[[Item, dict[str, float], date], Check]
# Rules whose check reads the bill: when such a rule stops finding a resource and the charge
# has not stopped, the row expires instead of counting as resolved.
BILLED_RULES: set[str] = set()
# The service (CUR product code) whose lines each of those checks reads: a CloudWatch Logs
# log group or an EFS file system named like a bucket bills TimedStorage-ByteHrs too
# (review of #224, round 3: S2). Or the row's own, read from it (R6b: RDS or EKS).
Service = str | Callable[[Item], str]
BILLED_SERVICE: dict[str, Service] = {}
# Data that may stay in the old class after the copy: objects over 5 GB (Batch Operations
# copies up to 5 GB) and Intelligent-Tiering objects under 128 KiB. Up to this share of the
# GB the rule saw still counts as moved.
LEFT_BEHIND_SHARE = 0.1
# S3 Standard grows from other writes too (uploads, logs), so its growth is read only on bill
# days (UTC dates) up to this long after the row was marked done: the 72 hours to not
# verified and 7 more days. Ordinary bill lag needs no slack (each run reads the two newest
# complete days again); the 7 days are for a copy run or confirmed late, or a gap in bill
# delivery. Later the row stays not verified (review of #224, round 4: S-r4-1; round 5:
# N-r5-2).
GROWTH_READ_FOR = timedelta(days=7)
_STANDARD_STORAGE = "TimedStorage-ByteHrs"


def bill_check(
    *rule_ids: str, service: Service, running: Callable[[dict[str, float]], bool] | None = None
) -> Callable[[BillCheckFn], CheckFn]:
    """Register a check that reads the resource's bill (the lines of ``service``). The check
    must hold on both of the account's two newest complete bill days, and both must be known
    (the account has bill lines in the Region that day): a missing day is a late bill, not a
    stop, and a charge gone one day may be a late line. ``running``: the charge still on the
    newest day, still filling, means the resource still runs (review of #224, round 3: B1)."""

    def register(fn: BillCheckFn) -> CheckFn:
        def run(item: Item) -> Check:
            if item.gone:
                return Check("gone", "resource_gone", item.gone_at)
            if item.bill is None:
                return UNCHANGED  # no bill to read: nothing is known
            before, complete, newest = item.bill
            if not (before.known and complete.known):
                # A day of the bill is missing, or billed in a mode without the charge:
                # nothing absent counts. In such a mode, the check says so (unless the
                # charge is still billed on the newest day: it still runs).
                mode = before.mode or complete.mode
                if mode is None or (running is not None and running(newest.billed)):
                    return UNCHANGED
                return Check("not_implemented", mode)
            if running is not None and running(newest.billed):
                return UNCHANGED  # still billed on the newest day: still running
            first = fn(item, before.billed, before.day)
            last = fn(item, complete.billed, complete.day)
            if first.outcome == last.outcome == "implemented":
                return last
            return UNCHANGED

        for rule_id in rule_ids:
            CHECKS[rule_id] = run
            BILLED_RULES.add(rule_id)
            BILLED_SERVICE[rule_id] = service
        return run

    return register


def _billed_qty(billed: dict[str, float], wanted: Callable[[str], bool]) -> float:
    return sum(qty for kind, qty in billed.items() if wanted(kind))


def _nat_hours(billed: dict[str, float]) -> bool:
    return _billed_qty(billed, lambda k: k == "NatGateway-Hours") > 0


def _endpoint_hours(billed: dict[str, float]) -> bool:
    return _billed_qty(billed, lambda k: k == "VpcEndpoint-Hours") > 0


def _provisioned_iops(billed: dict[str, float]) -> bool:
    return _billed_qty(billed, lambda k: k in _RDS_IOPS) > 0


# NAT gateway hours are AmazonEC2 lines, interface endpoint hours AmazonVPC lines (Amazon EC2
# and Amazon VPC Price List offers; Amazon VPC billing codes, read 25 Dec 2026).
@bill_check("R10_idle_nat", service="AmazonEC2", running=_nat_hours)
def _nat_not_billed(item: Item, billed: dict[str, float], day: date) -> Check:
    if _nat_hours(billed):
        return UNCHANGED
    return Check("implemented", "nat_gateway_not_billed")


@bill_check("R15_idle_vpc_endpoint", service="AmazonVPC", running=_endpoint_hours)
def _endpoint_not_billed(item: Item, billed: dict[str, float], day: date) -> Check:
    if _endpoint_hours(billed):
        return UNCHANGED
    return Check("implemented", "vpc_endpoint_not_billed")


@bill_check("R3b_rds_piops_gp3", service="AmazonRDS", running=_provisioned_iops)
def _rds_gp3_billed(item: Item, billed: dict[str, float], day: date) -> Check:
    """The io1/io2 IOPS charge stopped and gp3 storage is billed instead."""
    if _provisioned_iops(billed):
        return UNCHANGED
    if _billed_qty(billed, lambda k: k.startswith("RDS:") and "GP3-Storage" in k) <= 0:
        return UNCHANGED  # deleted, or moved to something else: not this fix
    return Check("implemented", "rds_storage_gp3_billed")


def _moved_to_standard(item: Item, billed: dict[str, float], day: date,
                       in_class: Callable[[str], bool]) -> bool:  # fmt: skip
    """The bucket's GB still in the class is at most LEFT_BEHIND_SHARE of the GB the rule
    saw (``averageGb``), and its S3 Standard GB grew by at least the rest since the rule
    found it (``standardGb``): the objects were moved, not deleted. Without the Standard GB
    of then, the growth cannot be told: not moved (review of #224, round 3: S2). A row
    marked done is read this way only on bill days up to VERIFY_WITHIN + GROWTH_READ_FOR
    after it was marked done: later, the bucket's other writes alone could pass for the
    move (review of #224, round 4: S-r4-1)."""
    if item.done_at is not None:
        last = (item.done_at + VERIFY_WITHIN + GROWTH_READ_FOR).astimezone(UTC).date()
        if day > last:
            return False
    before = item.current_config.get("averageGb")
    standard_then = item.current_config.get("standardGb")
    if not isinstance(before, int | float) or before <= 0:
        return False
    if not isinstance(standard_then, int | float) or standard_then < 0:
        return False
    days = calendar.monthrange(day.year, day.month)[1]
    left = _billed_qty(billed, in_class) * days
    grown = billed.get(_STANDARD_STORAGE, 0.0) * days - standard_then
    return left <= LEFT_BEHIND_SHARE * before and grown >= (1 - LEFT_BEHIND_SHARE) * before


@bill_check("R14_s3_ia_reads", service="AmazonS3")
def _ia_class_moved(item: Item, billed: dict[str, float], day: date) -> Check:
    names = str(item.current_config.get("storageClass") or "")
    classes = {code for code, name in _IA_CLASSES.items() if name in names}
    if classes and _moved_to_standard(item, billed, day, lambda k: _IA_STORAGE.get(k) in classes):
        return Check("implemented", "s3_class_not_billed")
    return UNCHANGED


@bill_check("R14_s3_int_frequent", service="AmazonS3")
def _int_moved(item: Item, billed: dict[str, float], day: date) -> Check:
    if _moved_to_standard(item, billed, day, lambda k: k.startswith("TimedStorage-INT-")):
        return Check("implemented", "s3_class_not_billed")
    return UNCHANGED


# The second set (ADR-031, review of #235). Each checks, as the first set, the two newest
# complete bill days (both known) and the newest day, still filling: the charge the rule found
# has stopped on both, and is not billed again on the newest (review of #235, round 2: B1).
# EBS volume, Client VPN and capacity reservation lines are AmazonEC2 and AmazonVPC lines
# (Amazon EC2 and Amazon VPC Price List offers); DynamoDB, Kinesis and Lambda lines their own.
def _io1_iops(billed: dict[str, float]) -> bool:
    return _billed_qty(billed, lambda k: k == _IO1_IOPS) > 0


def _ddb_standard_storage(billed: dict[str, float]) -> bool:
    return _billed_qty(billed, lambda k: k == _DDB_STORAGE) > 0


def _stream_hours(billed: dict[str, float]) -> bool:
    hours = (_SHARD_HOURS, _EXTENDED_HOURS, _STREAM_HOURS)
    return _billed_qty(billed, lambda k: k in hours) > 0


def _association_hours(billed: dict[str, float]) -> bool:
    return _billed_qty(billed, lambda k: k == _CVPN_HOURS) > 0


def _reservation_hours(billed: dict[str, float]) -> bool:
    kinds = _RESERVED | _UNUSED
    return _billed_qty(billed, lambda k: k.partition(":")[0] in kinds) > 0


def _provisioned_concurrency(billed: dict[str, float]) -> bool:
    return _billed_qty(billed, lambda k: k in _PROVISIONED) > 0


@bill_check("R3c_ebs_io1_gp3", service="AmazonEC2", running=_io1_iops)
def _ebs_gp3_billed(item: Item, billed: dict[str, float], day: date) -> Check:
    """The io1 IOPS charge stopped and gp3 storage is billed instead."""
    if _io1_iops(billed):
        return UNCHANGED
    if _billed_qty(billed, lambda k: k == "EBS:VolumeUsage.gp3") <= 0:
        return UNCHANGED  # deleted, or changed to something else: not this fix
    return Check("implemented", "ebs_gp3_billed")


@bill_check("R17_dynamodb_standard_ia", service="AmazonDynamoDB", running=_ddb_standard_storage)
def _dynamodb_ia_billed(item: Item, billed: dict[str, float], day: date) -> Check:
    """Standard storage stopped and Standard-IA storage is billed instead, on the table's own
    ARN only (``_bill_ids``)."""
    if _ddb_standard_storage(billed):
        return UNCHANGED
    if _billed_qty(billed, lambda k: k == f"IA-{_DDB_STORAGE}") <= 0:
        return UNCHANGED  # deleted: not this fix
    return Check("implemented", "dynamodb_ia_billed")


@bill_check("R19_idle_kinesis_stream", service="AmazonKinesis", running=_stream_hours)
def _stream_not_billed(item: Item, billed: dict[str, float], day: date) -> Check:
    if _stream_hours(billed):
        return UNCHANGED
    return Check("implemented", "kinesis_stream_not_billed")


@bill_check("R20_idle_client_vpn", service="AmazonVPC", running=_association_hours)
def _client_vpn_not_billed(item: Item, billed: dict[str, float], day: date) -> Check:
    if _association_hours(billed):
        return UNCHANGED
    return Check("implemented", "client_vpn_not_billed")


@bill_check("R22_unused_capacity_reservation", service="AmazonEC2", running=_reservation_hours)
def _reservation_not_billed(item: Item, billed: dict[str, float], day: date) -> Check:
    """Neither reserved nor unused hours: cancelled, and past any commitment's end."""
    if _reservation_hours(billed):
        return UNCHANGED
    return Check("implemented", "capacity_reservation_not_billed")


@bill_check("R16_lambda_provisioned_idle", service="AWSLambda", running=_provisioned_concurrency)
def _provisioned_concurrency_not_billed(item: Item, billed: dict[str, float], day: date) -> Check:
    """No provisioned concurrency billed under any ID of the function: its name, its ARN or
    any version or alias (``_bill_ids``)."""
    if _provisioned_concurrency(billed):
        return UNCHANGED
    return Check("implemented", "provisioned_concurrency_not_billed")


# --- R6b, R7 and R8: the customer's fix, seen by the rule's own check (OWN-CHECKS) --------


def _extended_support(billed: dict[str, float]) -> bool:
    """Any Extended Support line, whatever its quantity: a line is billed even when its
    quantity was not read. RDS bills ``ExtendedSupport:Yr1-Yr2:PostgreSQL11`` and the like,
    EKS ``AmazonEKS-Hours:extendedSupport``: matched without case, as the rule does
    (``analysis.billing.extended_support``)."""
    return any("extendedsupport" in kind.lower() for kind in billed)


def _support_service(item: Item) -> str:
    """The row's own service: the rule found an EKS cluster or an RDS database."""
    return "AmazonEKS" if item.current_config.get("service") == "eks" else "AmazonRDS"


# AWS: Extended Support charges "automatically stop" once the database is upgraded to a
# version in standard support, or deleted (Amazon RDS User Guide, "Amazon RDS Extended
# Support charges", read 1 Jan 2027). As every bill check: on both complete days, both known,
# and not billed again on the newest day, still filling.
@bill_check("R6b_extended_support", service=_support_service, running=_extended_support)
def _extended_support_not_billed(item: Item, billed: dict[str, float], day: date) -> Check:
    if _extended_support(billed):
        return UNCHANGED
    return Check("implemented", "extended_support_not_billed")


# R7's fix is the tag the scheduler stack acts on, read as the stack reads it
# (infra/cloudformation/scheduler/scheduler.py: ``TAG_KEY``, ``SPEC``, ``_days``, ``parse``).
# Tag keys are case-sensitive in EC2 and RDS (Amazon EC2 User Guide, "Tag your Amazon EC2
# resources"; Amazon RDS User Guide, "Tagging Amazon RDS resources"; read 1 Jan 2027), and the
# stack reads this key only, so another case is no schedule.
_SCHEDULE_SPEC = re.compile(
    r"^\s*(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})[;\s]+([A-Za-z,-]+)[;\s]+(\S+)\s*$"
)
_WEEK_DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_MINUTES_A_DAY = 24 * 60
_MINUTES_A_WEEK = 7 * _MINUTES_A_DAY
SCHEDULE_UNREADABLE = Check("not_implemented", "schedule_tag_unreadable")


def _schedule_days(text_: str) -> frozenset[int] | None:
    days: set[int] = set()
    for part in text_.upper().split(","):
        ends = part.split("-")
        if len(ends) == 1 and ends[0] in _WEEK_DAYS:
            days.add(_WEEK_DAYS.index(ends[0]))
        elif len(ends) == 2 and ends[0] in _WEEK_DAYS and ends[1] in _WEEK_DAYS:
            first, last = _WEEK_DAYS.index(ends[0]), _WEEK_DAYS.index(ends[1])
            days.update((first + i) % 7 for i in range((last - first) % 7 + 1))
        else:
            return None
    return frozenset(days)


def schedule_off_share(value: str | None) -> Decimal | None:
    """The share of a week a ``cloudoptics:schedule`` value keeps the resource stopped, as the
    scheduler stack reads the value (``parse``, ``Schedule.wants_running``: overnight from
    the start on a listed day to the end the next morning), or None when the stack cannot
    read it."""
    m = _SCHEDULE_SPEC.match(value or "")
    if m is None:
        return None
    h1, m1, h2, m2, days_text, tz_name = m.groups()
    if int(h1) > 23 or int(h2) > 24 or int(m1) > 59 or int(m2) > 59:
        return None
    start, end = int(h1) * 60 + int(m1), min(_MINUTES_A_DAY, int(h2) * 60 + int(m2))
    days = _schedule_days(days_text)
    if start == end or not days:
        return None
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    on = end - start if start < end else _MINUTES_A_DAY - start + end
    return Decimal(_MINUTES_A_WEEK - len(days) * on) / Decimal(_MINUTES_A_WEEK)


@check("R7_schedule_ec2", "R7_schedule_rds")
def _schedule_tagged(item: Item) -> Check:
    """The scan shows the tag the rule asks for, with a value the stack reads, on the
    resource: credited the share of the week it is off, at most the row's estimate. Only a scan
    taken after the row opened counts: the scan the rule found it in, or an older one, says
    nothing (couldn't check)."""
    r = item.resource
    if item.gone or r is None or r.state in ("terminated", "shutting-down", "deleting"):
        return Check("gone", "resource_gone", item.gone_at)
    if item.opened_at is None or r.last_seen_at <= item.opened_at:
        return NOT_SCANNED_SINCE
    if SCHEDULE_TAG not in r.tags:
        return UNCHANGED
    off = schedule_off_share(r.tags[SCHEDULE_TAG])
    if off is None or off <= 0:
        return SCHEDULE_UNREADABLE
    saved = _usd(Decimal(str(item.cost_now_usd_month)) * off)
    return Check("implemented", "schedule_tag_added", r.last_seen_at,
                 min(item.estimate_usd_month, saved))  # fmt: skip


# R8 advises a Compute Savings Plan for the payer. A Savings Plan applies to eligible usage
# once active, and Reserved Instances first (Savings Plans User Guide, "How Savings Plans
# apply to your AWS usage", read 1 Jan 2027): a Compute or EC2 Instance plan, or an EC2
# Reserved Instance, covers the usage R8 sized. Its fix: one active, started after the row
# opened. An offer gone without one is no purchase (defect shape 41).
COMMITMENT_RULES = frozenset({"R8_savings_plan"})
_COVERING_PLANS = frozenset({"Compute", "EC2Instance"})
# A reservation's upfront fee over its term, by the hour (AWS bills 730 hours a month).
HOURS_A_MONTH = Decimal(730)
COMMITMENTS_NOT_READ = Check("not_implemented", "commitments_not_read")
NO_COMMITMENT_BOUGHT = Check("not_implemented", "no_commitment_bought")


def _hourly(b: Bought) -> Decimal:
    """What it commits to by the hour: a plan's commitment (upfront or not, it is hourly:
    SavingsPlan ``commitment``), a reservation's hourly charges and its upfront fee spread
    over its term."""
    hourly = Decimal(str(b.hourly_usd or 0))
    if b.kind == "ec2_reserved" and b.upfront_usd and b.term_months:
        hourly += Decimal(str(b.upfront_usd)) / (b.term_months * HOURS_A_MONTH)
    return hourly


def _covers(b: Bought, opened_at: datetime) -> bool:
    """Active (SavingsPlan and ReservedInstances ``state``), started after the row opened,
    of a kind that covers the usage R8 sized, and committing to something."""
    if (b.state or "").lower() != "active" or b.starts_at is None or b.starts_at <= opened_at:
        return False
    if b.kind == "savings_plan" and b.plan_type not in _COVERING_PLANS:
        return False
    return b.kind in ("savings_plan", "ec2_reserved") and _hourly(b) > 0


@check("R8_savings_plan")
def _commitment_bought(item: Item) -> Check:
    """Credited in proportion to the hourly commitment bought against the one the row
    advised, at most its estimate. Without a purchase, only a read of every commitment that
    started after the row opened can say none was bought."""
    opened = item.opened_at
    bought = [b for b in item.commitments if opened is not None and _covers(b, opened)]
    if bought:
        estimate = Decimal(str(item.estimate_usd_month))
        advised = item.recommended_config.get("hourlyCommitmentUsd")
        if isinstance(advised, int | float) and advised > 0:
            share = sum((_hourly(b) for b in bought), Decimal(0)) / Decimal(str(advised))
            estimate *= min(Decimal(1), share)
        first = min(b.starts_at for b in bought if b.starts_at is not None)
        return Check("implemented", "commitment_bought", first, _usd(estimate))
    read = item.commitments_read_at
    if opened is None or read is None or read <= opened:
        return COMMITMENTS_NOT_READ
    return NO_COMMITMENT_BOUGHT


def _deleted(code: str) -> CheckFn:
    def run(item: Item) -> Check:
        return Check("implemented", code, item.gone_at) if item.gone else UNCHANGED

    return run


check("R1_unattached_ebs")(_deleted("volume_deleted"))
check("R2_idle_eip")(_deleted("address_released"))
check("R2_idle_lb")(_deleted("load_balancer_deleted"))


@check("R1_old_snapshot")
def _snapshot(item: Item) -> Check:
    if item.gone:
        return Check("implemented", "snapshot_deleted", item.gone_at)
    assert item.resource is not None
    if item.resource.config.get("storageTier") == "archive":
        archived = (item.fix.get("alternative") or {}).get("monthlyCostUsd")
        estimate = None
        if isinstance(archived, int | float):
            estimate = max(0.0, round(item.cost_now_usd_month - float(archived), 6))
        return Check("implemented", "snapshot_archived", item.resource.last_seen_at, estimate)
    return UNCHANGED


@check("R3_gp2_gp3")
def _gp3(item: Item) -> Check:
    if item.gone:
        return Check("gone", "resource_gone", item.gone_at)
    assert item.resource is not None
    if item.resource.config.get("volumeType") == "gp3":
        return Check("implemented", "volume_type_gp3", item.resource.last_seen_at)
    return UNCHANGED


@check("R4_idle_ec2")
def _instance_stopped(item: Item) -> Check:
    r = item.resource
    if item.gone or r is None:
        return Check("implemented", "instance_terminated", item.gone_at)
    if r.state in ("terminated", "shutting-down"):
        return Check("implemented", "instance_terminated", r.state_since)
    if r.state in ("stopped", "stopping"):
        return Check("implemented", "instance_stopped", r.state_since)
    return UNCHANGED


@check("R4_idle_rds")
def _database_stopped(item: Item) -> Check:
    r = item.resource
    if item.gone or r is None or r.state == "deleting":
        return Check("implemented", "database_deleted", item.gone_at)
    if r.state in ("stopped", "stopping"):
        return Check("implemented", "database_stopped", r.state_since)
    return UNCHANGED


@check("R5_rightsize_ec2", "R6_newer_generation", "R6_graviton")
def _instance_type(item: Item) -> Check:
    r = item.resource
    if item.gone or r is None or r.state in ("terminated", "shutting-down"):
        return Check("gone", "resource_gone", item.gone_at)
    target = item.recommended_config.get("instanceType")
    if target and r.config.get("instanceType") == target:
        return Check("implemented", "instance_type_changed", r.last_seen_at)
    return UNCHANGED


# R19 under Kinesis On-demand Advantage: true in a bill month that bills Advantage and in the
# month after, which carries it (``under_account_mode``; review of #235, round 6: the
# coordinator's words). ``EXPIRED_SAID`` and ``NOT_VERIFIED_SAID`` say it too.
_ADVANTAGE_SAID = (
    "This account was billed for Kinesis in {region} under On-demand Advantage this bill month "
    "or the month before. On-demand Advantage has no per-stream charge, so the bill cannot show "
    "whether the stream was deleted."
)
# R6b, R7, R8 and the workspace's settings (OWN-CHECKS, SETTINGS-FINGERPRINT), each said in
# several notes. A fix the check can still see is said to be credited once it sees it; one it
# can never see is said not to be (review of #269, round 2: n-r1-3).
_UNREADABLE_SAID = (
    "The scheduler cannot read the cloudoptics:schedule tag, or it never stops the resource."
)
_BOUGHT_SAID = "Savings Plan or Reserved Instance bought since this was found"
_NOT_READ_SAID = "has not read all your Savings Plans and Reserved Instances since this was found"
_SETTINGS_SAID = "Your workspace settings that this rule reads have changed since it found this"
_MARKED = "Marked done more than 72 hours ago."
_GONE_PLAN = "Cloudoptics no longer advises this plan, and "
_NOT_COUNTED = (
    ", so it was not counted as done or as a saving. It opens again if Cloudoptics advises it "
    "again."
)

# What Cloudoptics says on the timeline, by check code.
SAID = {
    "volume_deleted": "The volume is deleted.",
    "snapshot_deleted": "The snapshot is deleted.",
    "snapshot_archived": "The snapshot is in the archive tier.",
    "address_released": "The address is released.",
    "load_balancer_deleted": "The load balancer is deleted.",
    "volume_type_gp3": "The volume is gp3 now.",
    "instance_stopped": "The server is stopped.",
    "instance_terminated": "The server is terminated.",
    "database_stopped": "The database is stopped.",
    "database_deleted": "The database is deleted.",
    "instance_type_changed": "The server has the recommended type now.",
    "resource_gone": "The resource no longer exists.",
    "rule_no_longer_applies": "The rule no longer finds anything to change.",
    "nat_gateway_not_billed": "The bill shows no hours for the NAT gateway on two full days.",
    "vpc_endpoint_not_billed": "The bill shows no hours for the endpoint on two full days.",
    "rds_storage_gp3_billed": "The bill shows gp3 storage and no provisioned IOPS on two full "
    "days.",
    "s3_class_not_billed": "The bill shows the bucket's data moved into S3 Standard on two "
    "full days.",
    "ebs_gp3_billed": "The bill shows gp3 storage and no io1 IOPS for the volume on two full days.",
    "dynamodb_ia_billed": "The bill shows the table's storage in Standard-IA on two full days.",
    "kinesis_stream_not_billed": "The bill shows no hours for the stream on two full days.",
    "client_vpn_not_billed": "The bill shows no association hours for the endpoint on two "
    "full days.",
    "capacity_reservation_not_billed": "The bill shows no hours for the reservation on two "
    "full days.",
    "provisioned_concurrency_not_billed": "The bill shows no provisioned concurrency for the "
    "function on two full days.",
    "kinesis_on_demand_advantage": _ADVANTAGE_SAID,
    "extended_support_not_billed": "The bill shows no Extended Support charge on two full days.",
    "schedule_tag_added": "A scan shows the cloudoptics:schedule tag, in a form the scheduler "
    "reads.",
    "schedule_tag_unreadable": _UNREADABLE_SAID,
    "not_scanned_since": "No scan has run since this was found.",
    "commitment_bought": f"A {_BOUGHT_SAID} is active.",
    "no_commitment_bought": f"No {_BOUGHT_SAID} is active.",
    "commitments_not_read": f"Cloudoptics {_NOT_READ_SAID}.",
    "unchanged": "The latest scan shows no change yet.",
    "rule_changed": "Cloudoptics has changed how it checks for this since it found it, so the "
    "rule cannot confirm the change.",
    "settings_changed": f"{_SETTINGS_SAID}, so the rule cannot confirm the change.",
}
# The notes of a check code with a reason of its own, when the row expires or is not
# verified ({region}: the row's Region). The web shows ``SAID`` and ``NOT_VERIFIED_SAID`` too
# (apps/web/src/lib/check-words.json; review of #235, round 3: N-r3-1, the reviewer's words).
EXPIRED_SAID = {
    "rule_changed": "Cloudoptics has changed how it checks for this since it found it, and no "
    "longer finds it. It was not counted as done or as a saving, and opens again if Cloudoptics "
    "finds it again.",
    "kinesis_on_demand_advantage": "The rule no longer finds this stream. "
    + _ADVANTAGE_SAID
    + " It is not counted as done, and opens again if the rule finds it again.",
    "settings_changed": f"{_SETTINGS_SAID}, and the rule no longer finds it. It was not counted "
    "as done or as a saving, and opens again if the rule finds it again.",
    "no_commitment_bought": f"{_GONE_PLAN}no {_BOUGHT_SAID} is active{_NOT_COUNTED}",
    "commitments_not_read": f"{_GONE_PLAN}{_NOT_READ_SAID}{_NOT_COUNTED}",
}
NOT_VERIFIED_SAID = {
    "rule_changed": "Marked done more than 72 hours ago. Cloudoptics has changed how it checks "
    "for this since it found it, so the rule cannot confirm the change, and it is not counted "
    f"as a saving. It expires {RULE_CHANGED_FOR.days} days after it was marked done.",
    "kinesis_on_demand_advantage": "Marked done more than 72 hours ago. "
    + _ADVANTAGE_SAID
    + " It is checked again after each scan, and verified once two full bill days without "
    "On-demand Advantage show no charge for the stream.",
    "settings_changed": f"{_MARKED} {_SETTINGS_SAID}, so the rule cannot confirm the change, "
    f"and it is not counted as a saving. It expires {RULE_CHANGED_FOR.days} days after it was "
    "marked done.",
    "schedule_tag_unreadable": f"{_MARKED} {_UNREADABLE_SAID} It is credited once a scan shows "
    "a schedule the scheduler reads.",
    "no_commitment_bought": f"{_MARKED} No {_BOUGHT_SAID} is active yet. It is credited once "
    "one is.",
    "commitments_not_read": f"{_MARKED} Cloudoptics {_NOT_READ_SAID}. It is credited once it "
    "reads them and sees the purchase.",
}
# Marked done, and the changed rule could not confirm it within ``RULE_CHANGED_FOR`` (S1).
# Plainly: not confirmed after our rule changed, not counted, and never credited later: an
# expired row is not checked again (review of #269, round 2: n-r1-3).
DONE_EXPIRED_SAID = {
    "rule_changed": "Marked done, but Cloudoptics changed how it checks for this and could not "
    f"confirm the change within {RULE_CHANGED_FOR.days} days. It is not counted in your savings "
    "and will not be credited later. It opens again if Cloudoptics finds it again.",
    "settings_changed": "Marked done, but your workspace settings that this rule reads changed, "
    f"and the rule could not confirm the change within {RULE_CHANGED_FOR.days} days. It is not "
    "counted in your savings and will not be credited later. It opens again if Cloudoptics finds "
    "it again.",
}


def decide(item: Item, result: Check, now: datetime) -> str | None:
    """The status the check moves the item to, if any."""
    if item.status in OPEN:
        # Removed without being marked done: resolved outside Cloudoptics (FR-REC-07).
        if item.gone:
            return "resolved_externally"
        if result.outcome == "implemented":
            return "verified"
        if not item.stale:
            return None
        # No longer found by a changed rule, or under changed settings, without evidence: the
        # rule or the workspace changed, not the resource. Expired, reopened if found again
        # (RULE-FIX-VERIFY, SETTINGS-FINGERPRINT). The rule's own check seeing the resource
        # gone (a terminated server still listed) is evidence: as below.
        if (item.rule_changed or item.settings_changed) and result.outcome != "gone":
            return "expired"
        # Found from the bill and the charge has not stopped, or an offer gone without a
        # purchase: not fixed, just no longer found (busier, newer than the window, more IOPS,
        # the bills late). Expired, reopened if found again.
        if item.rule_id in BILLED_RULES or item.rule_id in COMMITMENT_RULES:
            return "expired"
        return "resolved_externally"
    if item.status in CHECKED:
        if result.outcome in ("implemented", "gone"):
            return "verified"
        scanned = item.bill_only or (
            item.resource is not None
            and (item.done_at is None or item.resource.last_seen_at > item.done_at)
        )
        if item.done_at is None or not scanned:
            return None
        # Nothing can confirm it under the changed rule or settings: it ends, never credited
        # (S1).
        ended = now - item.done_at >= RULE_CHANGED_FOR
        if result.code in (RULE_CHANGED.code, SETTINGS_CHANGED.code) and ended:
            return "expired"
        if item.status == "done" and now - item.done_at >= VERIFY_WITHIN:
            return "not_verified"
    return None


def _note(item: Item, result: Check, to_status: str) -> str:
    said = SAID.get(result.code, "")
    if to_status == "verified":
        if item.status in OPEN:
            return f"Cloudoptics found the change was made without being marked done. {said}"
        return f"Checked in {provider_label(item.provider)}. {said}"
    if to_status == "not_verified":
        if result.code in NOT_VERIFIED_SAID:
            return NOT_VERIFIED_SAID[result.code].format(region=item.region_id)
        return (
            "Marked done more than 72 hours ago, but the latest scan still shows no change. "
            "It is checked again after each scan."
        )
    if item.gone:
        return "The resource was removed outside Cloudoptics."
    if to_status == "expired" and item.status in CHECKED and result.code in DONE_EXPIRED_SAID:
        return DONE_EXPIRED_SAID[result.code]
    if to_status == "expired":
        # Bill-checked rules expire (``decide``): the bill may be missing a day, the Region
        # may lag, or the charge may still be billed (review of #235, round 3: N-r3-1); and
        # any rule changed since it found the row (``rule_changed``).
        if result.code in EXPIRED_SAID:
            return EXPIRED_SAID[result.code].format(region=item.region_id)
        return (
            "The rule no longer finds this, and the bill does not show the charge stopped on "
            "two full bill days, so it is not counted as done. It opens again if the rule "
            "finds it again."
        )
    return "This no longer applies: the resource changed outside Cloudoptics."


def _changed_at(item: Item, result: Check, now: datetime) -> datetime:
    seen = [t for t in (result.at, item.done_at) if t is not None]
    if not seen and item.resource is not None:
        seen.append(item.resource.last_seen_at)
    return min(seen) if seen else now


LOAD = text(
    "SELECT r.id, r.rule_id, r.rule_version, r.engine_version, r.status, "
    "r.provider_account_id AS account_id, "
    "r.resource_id, r.provider, r.region_id, r.current_config, "
    "r.recommended_config, r.cost_now_usd_month, r.savings_usd_month, r.fix, r.baseline, "
    "r.done_at, r.generation_id, r.resource_ref, r.first_detected_at, r.settings_fingerprint, "
    "s.id AS sid, s.resource_type, s.state, "
    "s.config, s.tags, s.arn, s.state_since, s.last_seen_at, s.deleted_at FROM recommendation r "
    "LEFT JOIN resource s ON s.id = r.resource_ref WHERE r.status = ANY(:statuses) "
    "ORDER BY r.id"
)
# The workspace's newest analysis run stored: each run stamps every row it finds, whatever
# its status, with its generation. A run that found nothing leaves an older one, so its rows
# read as found, as they did before this was read (review of #269, round 2: S-r1-1).
# Assumes a later run has the higher generation, whatever the worker's clock: a run reads
# this and stores above it (``analysis.engine.run_analysis``, round 3: S-r2-1) holding the
# workspace's lock (``lock_workspace``), so no second run reads it before the first commits,
# not even a stalled job queued again while its worker still runs (round 3 re-verify:
# n-r3-1). The daily check reads it, under the same lock, for rows whose rule changed only.
NEWEST_RUN = text("SELECT max(generation_id) FROM recommendation WHERE tenant_id = :t")
# PostgreSQL 16 §13.3.5 and §9.27.10 (read 1 Jan 2027): a transaction-level advisory lock is
# "automatically released at the end of the transaction", and a session holding it gets it
# again at once. The key is hashed from a namespaced text, as every advisory lock here is
# (``audit:``, ``billing-limit:``, ``reload:``...).
WORKSPACE_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))")


async def lock_workspace(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Hold the workspace's recommendations lock until the transaction ends: one analysis run
    or verification of a workspace at a time, whatever queued it. The job's run lock
    (``recommendations:<tenant>``, Procrastinate) already keeps them apart, except a stalled
    job queued again while its worker still runs (``platform.jobs.recover_stalled_jobs``).
    Take it first in the transaction, before any row or other advisory lock: a transaction
    waits for it holding nothing, so it is in no deadlock (PostgreSQL 16 §13.3.4: "acquire
    locks on multiple objects in a consistent order")."""
    await session.execute(WORKSPACE_LOCK, {"k": f"recommendations:{tenant_id}"})


def _item(
    row: Any,
    generation: int | None,
    settings: RuleSettings,
    versions: dict[str, int],
    engine_version: str,
) -> Item:
    """The row as the checks read it; ``versions`` is ``registry.rule_versions()`` and
    ``engine_version`` ``registry.ENGINE_VERSION``."""
    baseline = row.baseline or {}
    resource = None
    if row.sid is not None:
        resource = Observed(
            resource_type=row.resource_type,
            state=row.state,
            config=row.config or {},
            tags=row.tags or {},
            arn=row.arn,
            state_since=row.state_since,
            last_seen_at=row.last_seen_at,
            deleted_at=row.deleted_at,
        )
    suppressed = row.rule_id in settings.disabled_rules or (
        resource is not None and settings.ignores(resource.tags)
    )
    return Item(
        id=row.id,
        rule_id=row.rule_id,
        status=row.status,
        account_id=row.account_id.strip(),
        resource_id=row.resource_id,
        current_config=baseline.get("currentConfig", row.current_config or {}),
        recommended_config=baseline.get("recommendedConfig", row.recommended_config or {}),
        cost_now_usd_month=float(baseline.get("costNowUsdMonth", row.cost_now_usd_month)),
        estimate_usd_month=float(baseline.get("savingsUsdMonth", row.savings_usd_month)),
        fix=row.fix or {},
        done_at=row.done_at,
        stale=generation is not None and row.generation_id < generation,
        suppressed=suppressed,
        resource=resource,
        baseline=baseline,
        bill_only=row.resource_ref is None,
        provider=getattr(row, "provider", None) or "aws",
        region_id=getattr(row, "region_id", None) or "",
        rule_changed=versions.get(row.rule_id) != row.rule_version
        or row.engine_version != engine_version,
        # NULL: stored before the fingerprint (migration 0100), read as before.
        settings_changed=row.settings_fingerprint is not None
        and row.settings_fingerprint != settings_fingerprint(row.rule_id, settings),
        opened_at=row.first_detected_at,
    )


# A resource's bill lines of one service on some days, and the days, of those, on which its
# account has any bill lines in its Region (a day without any is missing, not empty).
BILLED_ON = text(
    "SELECT usage_date, usage_type, sum(usage_quantity) FROM cost_resource_daily "
    "WHERE provider = :p AND provider_account_id = :a AND region_id = :r "
    "AND service_code = :s AND usage_date = ANY(:days) "
    "AND (resource_id = ANY(:keys) OR resource_id LIKE ANY(:suffixes)) "
    "GROUP BY usage_date, usage_type"
)
BILLED_DAYS = text(
    "SELECT DISTINCT usage_date FROM cost_resource_daily WHERE provider = :p "
    "AND provider_account_id = :a AND region_id = :r AND usage_date = ANY(:days)"
)
# The usage types of one service that the account bills in the row's Region in each bill
# month from the month before the first day read to the newest day, with a resource ID or
# without:
# ``cost_resource_daily`` keeps only lines with one, so an account-level line (such as the
# On-demand Advantage shortfall) is read from ``cost_daily``.
ACCOUNT_USAGE_IN = text(
    "SELECT date_trunc('month', usage_date)::date, usage_type FROM cost_daily "
    "WHERE provider = :p AND provider_account_id = :a AND region_id = :r AND service_code = :s "
    "AND usage_date BETWEEN :since AND :until "
    "UNION SELECT date_trunc('month', usage_date)::date, usage_type FROM cost_resource_daily "
    "WHERE provider = :p AND provider_account_id = :a AND region_id = :r AND service_code = :s "
    "AND usage_date BETWEEN :since AND :until"
)


@dataclass(frozen=True)
class AccountMode:
    """A mode the account bills a service in, in which the check's charge is not billed at
    all: on a day under it, the charge's absence says nothing (the day is not known)."""

    # The usage types billed only in that mode (bare or with a Region prefix).
    billed: Callable[[str], bool]
    # Usage types billed only outside it: a month that bills one is not under the mode of
    # the month before (``under_account_mode``).
    cleared_by: Callable[[str], bool]
    # What the check returns when a complete day is under it (``SAID``, ``EXPIRED_SAID``).
    code: str


def _month_before(month: date) -> date:
    return (month - timedelta(days=1)).replace(day=1)


def under_account_mode(mode: AccountMode, billed: dict[date, set[str]], month: date) -> bool:
    """Whether the account bills in ``mode`` in ``month`` (its first day), from the usage
    types it bills in each bill month: a line of the mode in that month, or in the month
    before unless that month bills a usage type billed only outside the mode
    (``mode.cleared_by``). A bill month without a line of the mode ends it: two months back
    is not carried."""
    now = billed.get(month, set())
    if any(mode.billed(u) for u in now):
        return True
    before = billed.get(_month_before(month), set())
    return any(mode.billed(u) for u in before) and not any(mode.cleared_by(u) for u in now)


def _standard_stream_hours(usage_type: str) -> bool:
    """On-demand Standard's stream-hour, which On-demand Advantage does not bill."""
    return bare_usage_type(usage_type) == _STREAM_HOURS


# R19: under On-demand Advantage, an account-level setting for every on-demand stream in the
# Region, a stream bills no stream-hours, though it still exists; the rule says nothing
# either (review of #235, round 2: S-r2-1). AWS does not say how often the shortfall under
# its commitment is metered, so a day without an Advantage line may still be under it: once
# the account bills one in a bill month, every day of that month is (round 3: the metering
# gap), and of the month after, until that month bills ``OnDemand-StreamHour`` for any
# stream in the Region (On-demand Standard in effect) or a whole month passes without an
# Advantage line (round 5: the month boundary). We never credit a saving we cannot prove: a
# row may stay not verified for up to a month after the account leaves Advantage.
ACCOUNT_MODE: dict[str, AccountMode] = {
    "R19_idle_kinesis_stream": AccountMode(
        on_demand_advantage, _standard_stream_hours, "kinesis_on_demand_advantage"
    ),
}


def _bill_ids(item: Item) -> tuple[list[str], list[str]]:
    """The resource IDs (exact) and LIKE patterns the item's bill lines may carry.

    - By default its ID, its ARN, and any ID ending in ``/<id>`` or ``:<id>``.
    - R17: only the table's own ARN, as the rule took it from the bill (``tableArn``) or the
      scan has it: another table's index can be named like the table
      (``.../table/customers/index/orders``; review of #235, round 2: S2).
    - R16: every ID of the function: its name, its ARN and the ARN with any version or alias.
      Provisioned concurrency moved from one alias to another still runs (review of #235,
      round 2: S1).
    """
    arn = item.resource.arn if item.resource is not None else None
    rid = item.resource_id
    if item.rule_id == "R17_dynamodb_standard_ia":
        billed_arn = item.current_config.get("tableArn")
        exact = [x for x in (billed_arn, arn) if isinstance(x, str) and x]
        return exact or resource_keys(rid, arn, {}), []
    if item.rule_id == "R16_lambda_provisioned_idle":
        function = lambda_function(rid)
        if function is not None:
            name = function[0]
            partition = rid.split(":")[1] if rid.startswith("arn:") else "aws"
            base = f"arn:{partition}:lambda:{item.region_id}:{item.account_id}:function:{name}"
            return [name, base], [f"{_like(base)}:%"]
    return resource_keys(rid, arn, {}), [f"%/{_like(rid)}", f"%:{_like(rid)}"]


async def _with_bill(session: AsyncSession, item: Item, newest: dict[str, dict[str, date]]) -> Item:
    """The item with its resource's bill on its account's two newest complete bill days and
    on its newest day, still filling. The account's newest day comes from
    ``newest_bill_days``, as for the rules: each account's own (review of #224, round 3:
    B2). A day of a bill month in which the account bills its service in another mode
    (``ACCOUNT_MODE``), on any day to the newest, or of the month after unless that month
    shows the mode ended (``under_account_mode``), is not known: on the two complete days, the
    check then cannot say the charge stopped, and says why (the mode's code); the row stays
    open (expires once the rule no longer finds it), or marked done, is not verified, and
    nothing is credited (review of #235, round 2: S-r2-1; round 3: S-r3-1, the metering gap,
    N-r3-1)."""
    if item.provider not in newest:
        newest[item.provider] = await newest_bill_days(session, item.provider)
    last = newest[item.provider].get(item.account_id)
    if last is None:
        return item
    complete = complete_day(last)
    days = (complete - timedelta(days=1), complete, last)
    where = {"p": item.provider, "a": item.account_id, "r": item.region_id, "days": list(days)}
    known = {day for (day,) in await session.execute(BILLED_DAYS, where)}
    of = BILLED_SERVICE[item.rule_id]
    service = of(item) if callable(of) else of
    mode = ACCOUNT_MODE.get(item.rule_id)
    under: set[date] = set()
    if mode is not None:
        since = _month_before(days[0].replace(day=1))
        lines = await session.execute(
            ACCOUNT_USAGE_IN, {**where, "s": service, "since": since, "until": last}
        )
        by_month: dict[date, set[str]] = {}
        for month, usage_type in lines:
            if usage_type:
                by_month.setdefault(month, set()).add(usage_type)
        under = {day for day in days if under_account_mode(mode, by_month, day.replace(day=1))}
        known -= under
    keys, patterns = _bill_ids(item)
    rows = await session.execute(
        BILLED_ON, {**where, "s": service, "keys": keys, "suffixes": patterns}
    )
    billed: dict[date, dict[str, float]] = {day: {} for day in days}
    for day, usage_type, qty in rows:
        kind = bare_usage_type(usage_type)
        billed[day][kind] = billed[day].get(kind, 0.0) + float(qty or 0)

    code = mode.code if mode is not None else None

    def on(day: date) -> BillDay:
        return BillDay(day, day in known, billed[day], code if day in under else None)

    return replace(item, bill=(on(days[0]), on(days[1]), on(days[2])))


# R8's check: the newest read of each of the payer's connections that did not fail
# (``commitments.service.refresh``: ``sync_run``, status ``succeeded``, ``error_code``
# ``partial`` when an account or Region was not read), and the commitments that read listed
# and that have not ended. A plan or reservation no longer listed (returned, retired) is not
# read as held, however recently seen before.
COMMITMENT_READS = text(
    "SELECT DISTINCT ON (s.connection_id) s.connection_id, s.started_at, s.error_code "
    "FROM sync_run s JOIN cloud_connection c ON c.id = s.connection_id "
    "WHERE c.provider = :p AND trim(c.provider_account_id) = :a "
    "AND s.job_type = 'commitments.refresh' AND s.status = 'succeeded' "
    "ORDER BY s.connection_id, s.started_at DESC"
)
COMMITMENTS_LISTED = text(
    "SELECT kind, plan_type, state, hourly_commitment_usd, upfront_usd, term_months, starts_at "
    "FROM commitment WHERE connection_id = :c AND last_seen_at >= :since "
    "AND (ends_at IS NULL OR ends_at > :now)"
)


def _amount(value: Any) -> float | None:
    return None if value is None else float(value)


async def _with_commitments(session: AsyncSession, item: Item, now: datetime) -> Item:
    """The item with its payer's commitments as the newest reads listed them, and when the
    newest read started if every one of them read everything (otherwise None: a purchase
    the read missed cannot be told from none)."""
    reads = (
        await session.execute(COMMITMENT_READS, {"p": item.provider, "a": item.account_id})
    ).all()
    bought: list[Bought] = []
    for connection_id, started_at, _ in reads:
        rows = await session.execute(
            COMMITMENTS_LISTED, {"c": connection_id, "since": started_at, "now": now}
        )
        bought += [
            Bought(
                kind=r.kind,
                plan_type=r.plan_type,
                state=r.state,
                hourly_usd=_amount(r.hourly_commitment_usd),
                upfront_usd=_amount(r.upfront_usd),
                term_months=r.term_months,
                starts_at=r.starts_at,
            )
            for r in rows
        ]
    full = bool(reads) and all(error is None for _, _, error in reads)
    read_at = max(started for _, started, _ in reads) if full else None
    return replace(item, commitments=tuple(bought), commitments_read_at=read_at)


def baseline_of(row: Any) -> dict[str, Any]:
    """What a change is checked and credited against, from the recommendation's columns."""
    return {
        "currentConfig": row.current_config or {},
        "recommendedConfig": row.recommended_config or {},
        "costNowUsdMonth": float(row.cost_now_usd_month),
        "savingsUsdMonth": float(row.savings_usd_month),
    }


async def _event(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    recommendation_id: uuid.UUID,
    kind: str,
    *,
    from_status: str | None = None,
    to_status: str | None = None,
    body: str | None = None,
) -> None:
    await session.execute(
        text(
            "INSERT INTO recommendation_event (id, tenant_id, recommendation_id, actor_id, kind, "
            "from_status, to_status, body) VALUES (:id, :t, :r, NULL, :kind, :f, :to, :body)"
        ),
        {
            "id": uuid7(),
            "t": tenant_id,
            "r": recommendation_id,
            "kind": kind,
            "f": from_status,
            "to": to_status,
            "body": body,
        },
    )


async def _move(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    item: Item,
    result: Check,
    to_status: str,
    now: datetime,
) -> None:
    estimate = (
        result.estimate_usd_month
        if result.estimate_usd_month is not None
        else item.estimate_usd_month
    )
    verification = {
        "check": result.code,
        "outcome": result.outcome,
        "checkedAt": now.isoformat(),
        "estimateUsdMonth": round(estimate, 6),
    }
    changed = None if to_status == "not_verified" else _changed_at(item, result, now)
    baseline = item.baseline or {
        "currentConfig": item.current_config,
        "recommendedConfig": item.recommended_config,
        "costNowUsdMonth": item.cost_now_usd_month,
        "savingsUsdMonth": item.estimate_usd_month,
    }
    await session.execute(
        text(
            "UPDATE recommendation SET status = :s, verification = CAST(:v AS jsonb), "
            "changed_at = :changed, verified_at = :verified, baseline = CAST(:b AS jsonb), "
            "realised_savings_usd_month = NULL, realised_basis = NULL, realised_at = NULL "
            "WHERE id = :id"
        ),
        {
            "s": to_status,
            "v": json.dumps(verification),
            "changed": changed,
            "verified": now if to_status == "verified" else None,
            "b": json.dumps(baseline),
            "id": item.id,
        },
    )
    note = _note(item, result, to_status)
    await _event(
        session,
        tenant_id,
        item.id,
        "status_changed",
        from_status=item.status,
        to_status=to_status,
        body=note,
    )
    await audit.record(
        session,
        tenant_id=tenant_id,
        actor=SYSTEM,
        action="recommendation.status_changed",
        target_type="recommendation",
        target_id=str(item.id),
        before={"status": item.status},
        after={"status": to_status, "check": result.code},
    )


async def _record_check(session: AsyncSession, item: Item, result: Check, now: datetime) -> None:
    """Marked done, not confirmed yet: keep the last check for the detail page."""
    await session.execute(
        text(
            "UPDATE recommendation SET verification = CAST(:v AS jsonb), "
            "baseline = coalesce(baseline, CAST(:b AS jsonb)) WHERE id = :id"
        ),
        {
            "v": json.dumps(
                {"check": result.code, "outcome": result.outcome, "checkedAt": now.isoformat()}
            ),
            "b": json.dumps(
                {
                    "currentConfig": item.current_config,
                    "recommendedConfig": item.recommended_config,
                    "costNowUsdMonth": item.cost_now_usd_month,
                    "savingsUsdMonth": item.estimate_usd_month,
                }
            ),
            "id": item.id,
        },
    )


@dataclass(frozen=True)
class Measurement:
    before_days: int
    after_days: int
    before_usd_day: float | None
    after_usd_day: float | None

    @property
    def realised_usd_month(self) -> float | None:
        if self.before_usd_day is None or self.after_usd_day is None:
            return None
        return round((self.before_usd_day - self.after_usd_day) * WINDOW_DAYS, 6)


def compare(daily: dict[date, float], change_day: date, last_bill_day: date) -> Measurement:
    """The average daily cost before ``change_day`` (up to 30 days, from the first day the
    resource has a cost) against the days after it, up to 30 or the last day billed. The
    change day itself is left out of both; days without a cost after it count as zero."""
    after_end = min(last_bill_day, change_day + timedelta(days=WINDOW_DAYS))
    after_days = max(0, (after_end - change_day).days)
    start = change_day - timedelta(days=WINDOW_DAYS)
    before = {d: c for d, c in daily.items() if start <= d < change_day}
    if not before or after_days == 0:
        return Measurement(len(before), after_days, None, None)
    before_days = (change_day - min(before)).days
    after = sum(c for d, c in daily.items() if change_day < d <= after_end)
    return Measurement(
        before_days, after_days, sum(before.values()) / before_days, after / after_days
    )


def _like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def resource_keys(resource_id: str, arn: str | None, config: dict[str, Any]) -> list[str]:
    """How the CUR may name the resource: its ID, its ARN, or (addresses) the public IP."""
    keys = [resource_id]
    if arn:
        keys.append(arn)
    ip = config.get("publicIp")
    if isinstance(ip, str) and ip:
        keys.append(ip)
    return keys


MEASURE_DUE = text(
    "SELECT r.id, r.status, r.provider, r.provider_account_id AS account_id, r.resource_id, "
    "r.changed_at, r.savings_usd_month, "
    "r.verification, r.baseline, r.realised_at, s.arn FROM recommendation r "
    "LEFT JOIN resource s ON s.id = r.resource_ref "
    "WHERE r.status IN ('verified', 'resolved_externally') AND r.changed_at IS NOT NULL "
    "AND r.changed_at > :oldest AND coalesce((r.verification->'measurement'->>'afterDays')::int, "
    "0) < :window ORDER BY r.id"
)


async def measure(session: AsyncSession, tenant_id: uuid.UUID, now: datetime) -> int:
    """Realised savings for verified and externally resolved recommendations whose bills
    cover at least 7 days after the change. Returns how many were measured."""
    rows = (
        await session.execute(MEASURE_DUE, {"oldest": now - MEASURE_FOR, "window": WINDOW_DAYS})
    ).all()
    measured = 0
    last_bill: dict[tuple[str, str], date | None] = {}
    for r in rows:
        account = r.account_id.strip()
        key = (r.provider, account)
        if key not in last_bill:
            last_bill[key] = (
                await session.execute(
                    text(
                        "SELECT max(usage_date) FROM cost_daily WHERE provider = :p "
                        "AND provider_account_id = :a"
                    ),
                    {"p": r.provider, "a": account},
                )
            ).scalar_one()
        last = last_bill[key]
        change_day = r.changed_at.astimezone(UTC).date()
        if last is None or (last - change_day).days < MIN_AFTER_DAYS:
            continue
        baseline = r.baseline or {}
        keys = resource_keys(r.resource_id, r.arn, baseline.get("currentConfig") or {})
        suffixes = [f"%/{_like(r.resource_id)}", f"%:{_like(r.resource_id)}"]
        daily = {
            d: float(c)
            for d, c in await session.execute(
                text(
                    "SELECT usage_date, sum(effective_cost_usd) FROM cost_resource_daily "
                    "WHERE provider = :p AND provider_account_id = :a AND usage_date >= :start "
                    "AND usage_date <= :end "
                    "AND (resource_id = ANY(:keys) OR resource_id LIKE ANY(:suffixes)) "
                    "GROUP BY usage_date"
                ),
                {
                    "p": r.provider,
                    "a": account,
                    "start": change_day - timedelta(days=WINDOW_DAYS),
                    "end": change_day + timedelta(days=WINDOW_DAYS),
                    "keys": keys,
                    "suffixes": suffixes,
                },
            )
        }
        m = compare(daily, change_day, last)
        verification = r.verification or {}
        realised = m.realised_usd_month
        basis: str | None = "cur"
        if realised is None:
            if r.status == "verified":
                estimate = verification.get("estimateUsdMonth", baseline.get("savingsUsdMonth"))
                realised = float(estimate if estimate is not None else r.savings_usd_month)
                basis = "estimate"
            else:
                basis = None  # resolved outside Cloudoptics: credited only from the bills
        verification["measurement"] = {
            "beforeDays": m.before_days,
            "afterDays": m.after_days,
            "beforeUsdDay": None if m.before_usd_day is None else round(m.before_usd_day, 6),
            "afterUsdDay": None if m.after_usd_day is None else round(m.after_usd_day, 6),
            "measuredAt": now.isoformat(),
        }
        await session.execute(
            text(
                "UPDATE recommendation SET realised_savings_usd_month = :v, realised_basis = :b, "
                "realised_at = CASE WHEN CAST(:v AS numeric) IS NULL THEN NULL ELSE :now END, "
                "verification = CAST(:ver AS jsonb) WHERE id = :id"
            ),
            {
                "v": realised,
                "b": basis,
                "now": now,
                "ver": json.dumps(verification),
                "id": r.id,
            },
        )
        if realised is not None and r.realised_at is None:
            measured += 1
            await _event(session, tenant_id, r.id, "savings_measured")
            await audit.record(
                session,
                tenant_id=tenant_id,
                actor=SYSTEM,
                action="recommendation.savings_measured",
                target_type="recommendation",
                target_id=str(r.id),
                after={"realisedUsdMonth": round(realised, 2), "basis": basis},
            )
    return measured


async def verify(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    now: datetime | None = None,
    *,
    generation: int | None = None,
    settings: RuleSettings | None = None,
    bill_ends: dict[str, date] | None = None,
) -> dict[str, int]:
    """Check every open, done and not verified recommendation, then measure realised
    savings. ``generation`` is the analysis run just stored, when called after one: rows
    from older runs are no longer found by their rule. Without one (the daily check), the
    workspace's newest run stored is read for the rows whose rule or settings changed only, so
    one the latest run did not find reads so here too (review of #269, round 2: S-r1-1;
    SETTINGS-FINGERPRINT); any other row
    the latest run did not find was closed by that run's own check (round 3: S-r2-1).
    ``bill_ends`` is that run's
    ``newest_bill_days`` (AWS), so the bill is read on the rules' own days and the newest
    days are read once per analysis (review of #224, round 4: S-r4-2). Inside a
    tenant-scoped transaction, holding the workspace's lock (``lock_workspace``, taken here
    if the transaction does not hold it yet): call it before the transaction takes any other
    lock."""
    await lock_workspace(session, tenant_id)
    now = now or datetime.now(UTC)
    daily = generation is None
    if generation is None:
        generation = (await session.execute(NEWEST_RUN, {"t": tenant_id})).scalar()
    settings = settings or await load_rule_settings(session)
    rows = (await session.execute(LOAD, {"statuses": [*OPEN, *CHECKED]})).all()
    counts = {"verified": 0, "not_verified": 0, "resolved": 0, "expired": 0}
    newest: dict[str, dict[str, date]] = {} if bill_ends is None else {"aws": bill_ends}
    versions = rule_versions()
    for row in rows:
        item = _item(row, generation, settings, versions, registry.ENGINE_VERSION)
        if daily and not (item.rule_changed or item.settings_changed):
            # The run that no longer found it checked it then: nothing here to add.
            item = replace(item, stale=False)
        if item.rule_id in BILLED_RULES:
            item = await _with_bill(session, item, newest)
        if item.rule_id in COMMITMENT_RULES:
            item = await _with_commitments(session, item, now)
        result = check_item(item)
        to_status = decide(item, result, now)
        if to_status is None:
            if item.status in CHECKED:
                await _record_check(session, item, result, now)
            continue
        await _move(session, tenant_id, item, result, to_status, now)
        counts["resolved" if to_status == "resolved_externally" else to_status] += 1
    counts["measured"] = await measure(session, tenant_id, now)
    return counts
