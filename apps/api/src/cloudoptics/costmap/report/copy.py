"""Customer text of the report, by stable reason key (S45: ``words.ts`` and this module are the
only places customer text lives; plan Task 26 adds the templates and ``BANNED_WORDS``).

Pure. ``gate.py`` and ``simulate.py`` emit reason keys and take their sentence from here.

- ``capacity_history``: ``GroupInServiceInstances`` is "Reported if metrics collection is
  enabled", and "Group metrics are available at one-minute granularity at no additional charge,
  but you must enable them". The console step: "On the **Monitoring** tab, select the **Auto
  Scaling group metrics collection**, **Enable** check box"
  (https://docs.aws.amazon.com/autoscaling/ec2/userguide/ec2-auto-scaling-metrics.html, read
  22 Dec 2026).
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

#: The sentence shown after "couldn't check: " or "couldn't price: ", by reason key.
REASON_TEXT: Mapping[str, str] = MappingProxyType(
    {
        "cpu": (
            "CloudWatch had no CPU readings for these servers in the last 28 days, so step "
            "scaling can't be modelled."
        ),
        "capacity_history": (
            "We couldn't see how many servers ran each hour, so step scaling can't be "
            "modelled. To fix it, turn on group metrics collection for this Auto Scaling "
            "group: in the EC2 console, open Auto Scaling groups, choose the group and, on the "
            "Monitoring tab, tick Auto Scaling group metrics collection, Enable. AWS doesn't "
            "charge for it."
        ),
        "history": ("Less than 28 days of traffic history, so step scaling can't be modelled yet."),
        "not_profiled": (
            "Traffic hasn't been read for this since it changed, so step scaling can't be "
            "modelled yet. It is read again on the next daily run."
        ),
        "profile_outdated": (
            "This was measured before an update to how we work out the range, so the range "
            "can't be shown yet. It is refreshed at the next daily usage check."
        ),
        "profile_outdated_stopped": (
            "This was measured before an update to how we work out the range, and the daily "
            "usage check isn't running for this account. To refresh it, reconnect the account "
            "if it shows a connection problem, make sure its cost map is on, and turn traffic "
            "reading on from the application page (Turn on traffic reading)."
        ),
        "profile_outdated_over_limit": (
            "This was measured before an update to how we work out the range, so the range "
            "can't be shown. Traffic isn't read for this while it is over the profiling limit, "
            "so it isn't measured again."
        ),
        "crossings_all_vetoed": (
            "Which choice is cheaper changes with traffic, but only at traffic levels where "
            "this option can't run, so there is no switching point to show."
        ),
        "unmatched_lines": "part of this bill isn't modelled yet",
        "price_not_cached": "price not cached yet",
        "price_not_listed": "AWS lists no price for this",
        "price_version_partial": (
            "AWS is publishing new prices; we'll check this one again within a week"
        ),
    }
)
