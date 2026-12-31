"""The recommendation in the words the web app shows (ADR-033 §5).

The rule names, evidence labels and undo sentences are copies of the web app's
(``apps/web/src/lib/rules.ts`` ``RULES``, ``pages/Recommendations.tsx`` ``EVIDENCE`` and
``UNDO``, ``lib/providers.ts``); ``tests/test_jira_words.py`` fails when they drift apart. An
unknown rule or evidence kind is shown by its id, as the web app does.

Money is in the requester's currency at today's rate (``fx.view.Wording``, PRD v2 CUR), the
one conversion the API does; the description ends with the currency line every email has.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from cloudoptics.fx.view import Wording
from cloudoptics.integrations.jira.adf import IssueView

RULES: dict[str, str] = {
    "R1_unattached_ebs": "Unattached volume",
    "R1_old_snapshot": "Old snapshot",
    "R2_idle_eip": "Idle Elastic IP",
    "R2_idle_lb": "Idle load balancer",
    "R3_gp2_gp3": "gp2 to gp3",
    "R4_idle_ec2": "Idle server",
    "R4_idle_rds": "Unused database",
    "R5_rightsize_ec2": "Smaller server size",
    "R6_newer_generation": "Older server type",
    "R6_graviton": "Move to Graviton (Arm)",
    "R7_schedule_ec2": "Office-hours schedule (server)",
    "R7_schedule_rds": "Office-hours schedule (database)",
    "R6b_extended_support": "Extended Support charge",
    "R10_idle_nat": "Idle NAT gateway",
    "R3b_rds_piops_gp3": "Database storage to gp3",
    "R14_s3_ia_reads": "S3 data read too often for its class",
    "R14_s3_int_frequent": "S3 Intelligent-Tiering with nothing to tier",
    "R15_idle_vpc_endpoint": "Unused VPC endpoint",
    "R3c_ebs_io1_gp3": "Volume io1 to gp3",
    "R17_dynamodb_standard_ia": "DynamoDB table to Standard-IA",
    "R19_idle_kinesis_stream": "Unused Kinesis data stream",
    "R20_idle_client_vpn": "Unused Client VPN endpoint",
    "R22_unused_capacity_reservation": "Unused capacity reservation",
    "R16_lambda_provisioned_idle": "Unused Lambda provisioned concurrency",
    "R8_savings_plan": "Savings Plan",
    "DO1_unattached_volume": "Unattached volume (DigitalOcean)",
    "DO2_unassigned_reserved_ip": "Unassigned reserved IP (DigitalOcean)",
    "DO3_old_snapshot": "Old snapshot (DigitalOcean)",
    "DO4_idle_droplet": "Idle Droplet (DigitalOcean)",
    "DO5_idle_load_balancer": "Idle load balancer (DigitalOcean)",
}

UNDO: dict[str, str] = {
    "reversible": "You can undo this at any time; the steps to undo it are below.",
    "with_snapshot": "A backup snapshot is kept, so it can be restored from that.",
    "irreversible": "This cannot be undone, so check nothing still needs it first.",
}

EVIDENCE: dict[str, str] = {
    "state": "State",
    "created": "Created",
    "lastSnapshot": "Last snapshot",
    "started": "Snapshot taken",
    "sourceVolume": "Volume it came from",
    "healthyTargets": "Healthy targets",
    "idleDays": "Idle for (days)",
    "volumeType": "Volume type",
    "peakCpuPercent": "Highest CPU use",
    "busiestDayNetworkMb": "Busiest day's network",
    "stopSavesUsdMonth": "Stopping saves",
    "volumesUsdMonth": "Its disks cost",
    "maxConnections": "Most connections at once",
    "cpuP95Percent": "CPU use, 95% of the time under",
    "iopsP95": "Disk operations a second, 95% of the time under",
    "cpuPercentile": "CPU use, nearly always under",
    "projectedCpuPercent": "Expected CPU use after the change",
    "computeOptimizer": "AWS Compute Optimizer says",
    "previousGeneration": "Server family",
    "architecture": "Processor type",
    "nonProduction": "Non-production because it is",
    "runningHoursPercent": "Hours it was running",
    "scheduledHoursPerWeek": "Running on the schedule",
    "hoursOffPerMonth": "Off on the schedule",
    "hourlyRateUsd": "Costs per hour (USD)",
    "storageClass": "Storage class",
    "storedGb": "Average data stored (GB)",
    "retrievalUsd": "Charged for reading it",
    "earlyDeleteUsd": "Charged for deleting early",
    "feeDays": "Days with read or early-delete charges",
    "standardUsdGbMonth": "Your S3 Standard price (a GB a month)",
    "monitoringUsd": "Intelligent-Tiering monitoring fee",
    "monitoredObjects": "Objects charged the monitoring fee",
    "lowerTierGb": "Data in cheaper tiers (GB)",
    "oneOffUsd": "One-off cost to move the objects, at most",
    "paybackMonths": "Paid back by the saving in",
    "bucketVersioning": "Bucket versioning",
    "provisionedIops": "Provisioned IOPS (highest)",
    "gp3IncludedIops": "IOPS gp3 includes",
    "iopsUsdMonth": "IOPS charge",
    "volumeIops": "Provisioned IOPS",
    "volumeGib": "Size (GiB)",
    "gp3Throughput": "gp3 throughput set to (MiB/s)",
    "storageUsd": "Storage charge",
    "throughputUsd": "Read and write charge",
    "storedGbMonth": "Data stored (GB-months)",
    "dataWritten": "Data written",
    "streamMode": "Capacity mode",
    "shards": "Shards",
    "connectionHours": "Connection hours",
    "subnetAssociations": "Subnets associated",
    "instanceType": "Instance type",
    "reservedInstances": "Instances reserved",
    "usedHours": "Hours an instance ran in it",
    "capacityCommitment": "Commitment",
    "provisionedConcurrencyUsd": "Provisioned concurrency charge",
    "provisionedGbSeconds": "Provisioned concurrency billed (GB-seconds)",
    "provisionedRequestGbSeconds": "Requests it served (GB-seconds)",
    "endpointBytes": "Data processed (GB)",
    "availabilityZones": "Availability Zones",
    "extendedSupportUsd": "Extended Support charge",
    "billedDays": "Days billed",
    "billedThrough": "Bill read up to",
    "usageType": "Billed as",
    "natHours": "Hours billed",
    "natBytes": "Data processed (GB)",
    "routeTables": "Route tables sending traffic to it",
    "eligibleOnDemandUsdHour": "On-demand spend a Savings Plan could cover",
    "baselineP10UsdHour": "Quiet-hour level (10th percentile)",
    "nettedSavingsUsdMonth": "Other savings taken off first",
    "awsHourlyCommitmentUsd": "AWS recommends (an hour)",
    "coveragePercent": "Covered by Savings Plans now",
    "usageDeclineTolerancePercent": "Usage can fall before any goes unused",
}

PERCENT = frozenset(
    {
        "peakCpuPercent",
        "cpuP95Percent",
        "cpuPercentile",
        "projectedCpuPercent",
        "runningHoursPercent",
        "coveragePercent",
        "usageDeclineTolerancePercent",
    }
)
MONEY = frozenset({"stopSavesUsdMonth", "volumesUsdMonth", "nettedSavingsUsdMonth", "iopsUsdMonth"})
# Amounts over the window shown (or once, without days).
MONEY_WINDOW = frozenset(
    {
        "extendedSupportUsd",
        "retrievalUsd",
        "earlyDeleteUsd",
        "monitoringUsd",
        "oneOffUsd",
        "storageUsd",
        "throughputUsd",
        "provisionedConcurrencyUsd",
    }
)
MONEY_HOUR = frozenset({"eligibleOnDemandUsdHour", "baselineP10UsdHour", "awsHourlyCommitmentUsd"})
DATES = frozenset({"created", "lastSnapshot", "started", "billedThrough"})

ACCOUNT: dict[str, str] = {
    "aws": "AWS account",
    "gcp": "Google Cloud project",
    "azure": "Azure subscription",
    "digitalocean": "DigitalOcean team",
}

BASIS = {
    "effective_rate": "Worked out at your own AWS rate.",
    "list_price": "Worked out at AWS list price.",
}


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _js(value: float) -> str:
    """A number as JavaScript's ``String(n)`` writes it: 1.0 is "1"."""
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _grouped(value: float) -> str:
    """``toLocaleString('en-GB')``: thousands grouped, at most three decimal places."""
    return f"{value:,.3f}".rstrip("0").rstrip(".")


def _whole(value: float) -> str:
    """``toLocaleString('en-GB', { maximumFractionDigits: 0 })``: thousands grouped, rounded
    to a whole number, halves away from zero (``Intl.NumberFormat``'s ``halfExpand``)."""
    return f"{int(Decimal(str(value)).quantize(Decimal(1), rounding=ROUND_HALF_UP)):,}"


def _day(value: str) -> str:
    try:
        d = date.fromisoformat(value[:10])
    except ValueError:
        return value
    return f"{d.day} {d:%b %Y}"


def evidence_value(item: dict[str, Any], words: Wording) -> str:
    """One evidence value as the web app writes it (``evidenceValue``)."""
    kind, v = item.get("kind"), item.get("value")
    if v is None:
        return "not known"
    days = f" over {item['days']} days" if _number(item.get("days")) else ""
    if kind in PERCENT and _number(v):
        return f"{_js(v)}%{days}"
    if kind in MONEY and _number(v):
        return f"{words.latest(v)} a month"
    if kind in MONEY_WINDOW and _number(v):
        return f"{words.latest(v)}{days}"
    if kind in ("billedDays", "feeDays") and _number(item.get("days")):
        return f"{_js(v)} of the last {item['days']}"
    if kind == "paybackMonths" and _number(v):
        return f"{_js(v)} months"
    if kind == "monitoredObjects" and _number(v):
        return _grouped(v)
    if kind in ("bucketVersioning", "capacityCommitment") and v == "unknown":
        return "Not on the bill: the first steps check it"
    if kind in ("provisionedGbSeconds", "provisionedRequestGbSeconds") and _number(v):
        return f"{_whole(v)}{days}"
    # Hourly prices AWS sets in USD stay in USD, labelled (CUR AC4 exception).
    if kind in MONEY_HOUR and _number(v):
        return f"USD {_js(v)} an hour{days}"
    if kind == "busiestDayNetworkMb" and _number(v):
        return f"{_js(v)} MB{days}"
    if kind == "scheduledHoursPerWeek" and _number(v):
        return f"{_js(v)} hours a week"
    if kind == "hoursOffPerMonth" and _number(v):
        return f"{round(v)} hours a month"
    # A unit price the API sends unrounded: rounded, once, to 6 decimal places.
    if kind in ("hourlyRateUsd", "standardUsdGbMonth") and _number(v):
        return f"USD {_js(round(v, 6))}"
    if kind == "nonProduction" and isinstance(v, str):
        return re.sub(r"^name ", "named ", re.sub(r"^tag ", "tagged ", v))
    if kind in DATES and isinstance(v, str):
        return _day(v)
    if kind == "computeOptimizer":
        return re.sub(r"([a-z])([A-Z])", r"\1 \2", str(v)).lower()
    since = f" for {round(item['sinceDays'])} days" if _number(item.get("sinceDays")) else ""
    # Numbers as JavaScript writes them: 2040.0 is "2040" (review of #224, round 4: N-r4-1).
    return f"{_js(v) if _number(v) else v}{days}{since}"


def steps(fix: dict[str, Any]) -> list[str]:
    """Plain-language steps only (the checklist, else the console clicks). Commands stay in
    Cloudoptics, behind the link: a ticket is read by people, not pasted into a shell."""
    checklist = fix.get("checklist")
    if isinstance(checklist, list) and checklist:
        return [str(s) for s in checklist if isinstance(s, str)]
    console = fix.get("console")
    if isinstance(console, dict) and isinstance(console.get("steps"), list):
        return [str(s) for s in console["steps"] if isinstance(s, str)]
    return []


def issue_view(rec: Any, words: Wording, link: str) -> IssueView:
    """What the issue says about ``rec`` (a ``recommendation`` row)."""
    fix = rec.fix if isinstance(rec.fix, dict) else {}
    evidence = rec.evidence if isinstance(rec.evidence, list) else []
    notes = fix.get("notes")
    return IssueView(
        recommendation_id=str(rec.id),
        title=rec.title,
        rule_name=RULES.get(rec.rule_id, rec.rule_id),
        saving=words.latest(rec.savings_usd_month),
        cost_now=words.latest(rec.cost_now_usd_month),
        cost_after=words.latest(rec.cost_after_usd_month),
        basis=f"{BASIS.get(rec.savings_basis, '')} {words.footer()}".strip(),
        undo=UNDO.get(rec.reversibility, ""),
        steps=steps(fix),
        notes=notes if isinstance(notes, str) else "",
        evidence=[
            (EVIDENCE.get(str(e.get("kind")), str(e.get("kind"))), evidence_value(e, words))
            for e in evidence
            if isinstance(e, dict)
        ],
        where=(
            f"{ACCOUNT.get(rec.provider, 'Account')} {rec.account_id}, {rec.region_id}, "
            f"{rec.resource_id}"
        ),
        link=link,
    )
