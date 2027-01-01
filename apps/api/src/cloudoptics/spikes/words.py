"""The spike warning's customer text (ADR-039 §6), in one place, in the house style of
``costmap/report/copy.py``: plain words, no unexplained jargon, amounts said as estimates.

Why bills come later: AWS "updates your Cost and Usage Report at least once a day until your
charges are finalized" (CUR User Guide, "Understanding your report versions"), and Data Exports
"refreshes your exports each time the source data is updated. For CUR 2.0, this occurs at least
once a day" (Data Exports, "Understanding export delivery"); both read 1 Jan 2027. Usage
metrics arrive within minutes, so a warning from them comes a day or more before the bill.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

SUBJECT_ONE = "Early warning: {what} cost about {estimate} in one hour ({times})"
SUBJECT_MANY = "Early warning: {count} jumps in AWS usage (estimates)"
INTRO = "Your AWS usage jumped. These are early estimates from AWS's hourly usage figures:"
ESTIMATE_NOTE = (
    "Each amount is our estimate, from the usage AWS reports each hour and AWS's public list "
    "prices before any discount. It is not a charge."
)
BILL_TIMING = (
    "AWS's bill for these hours comes later: AWS updates its cost and usage data at least once "
    "a day, so a day's charges can take a day or more to show. Cloudoptics puts the billed "
    "amount next to each estimate once that day's bill is in."
)
ENDED = "back to usual since {ended}"
ONGOING = "high until at least {last}"
USUAL_NONE = "when nothing usually runs at that hour"
TIMES = "{ratio} times usual"
NEW_USE = "new use"
SETTINGS = (
    "A workspace admin can change the thresholds and quiet hours, or turn these warnings off, "
    "in Cloudoptics: {link}"
)
HOUR = "{day}, {start} to {end} ({zone})"
HEAD = "{when}: {what} in account {account} ({region}): about {estimate} in that hour, {against}"
AGAINST = "against about {usual} usual ({times})"

#: What each source is called in the text.
WHAT: Mapping[str, str] = MappingProxyType(
    {
        "bedrock": "Amazon Bedrock model {item}",
        "compute": "EC2 instances ({item} vCPUs)",
        "nat": "NAT gateway {item} data processing",
    }
)

#: Why a line or a Region was not checked (``spike_check.gaps``, ``status`` reasons), by key.
REASON: Mapping[str, str] = MappingProxyType(
    {
        "model_not_mapped": "We don't have this model's price yet, so we couldn't estimate it.",
        "no_global_price": "AWS lists no price for this model's global profile here.",
        "no_price": "AWS's price list has no price for this here yet, so we couldn't estimate it.",
        "unit": "AWS lists this price in a unit we don't read, so we couldn't estimate it.",
        "no_instances_of_class": (
            "We saw no running instances of this kind in the account, so we couldn't price "
            "its vCPUs."
        ),
        "not_linux": "Some of these instances aren't Linux, so we couldn't price their vCPUs.",
        "read_failed": "We couldn't read AWS's usage figures here this hour.",
        "no_permission": (
            "The read-only role in this account isn't allowed to read AWS's usage figures here "
            "(an organization policy may block it), so this wasn't checked."
        ),
        "assume_failed": "We couldn't sign in to this account with the read-only role.",
        "no_resource_access": "The read-only role isn't set up in this account.",
        "read_limit_reached": (
            "This month's CloudWatch read limit is reached. Raise it on the Cloud Map page, or "
            "checks start again next month."
        ),
        "daily_budget": (
            "Today's reads for this workspace are used up; checks start again tomorrow."
        ),
        "no_read_limit": (
            "This month's CloudWatch read limit isn't set yet; it is set when your applications "
            "are first profiled."
        ),
        "cloudwatch_not_accepted": (
            "An admin hasn't accepted the small CloudWatch charge for this connection yet."
        ),
        "connection_not_usable": "This connection isn't working, so it wasn't checked.",
    }
)
