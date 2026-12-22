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

#: The veto engine (Task 21): how a "couldn't check" veto starts. The fixes below follow it.
VETO_COULDNT_CHECK = "We couldn't check whether this option fits."

#: The fix shown after ``VETO_COULDNT_CHECK``, by key (``deploy/vetoes.py`` ``fix_key`` picks the
#: key from the fact it could not read). Each one names what clears it.
VETO_FIX: Mapping[str, str] = MappingProxyType(
    {
        "answer_q5": "Answer question 5 on this application's page.",
        "answer_q6": "Answer question 6 on this application's page.",
        "launch_type": (
            "This ECS service places its tasks through capacity providers of your own, so we "
            "can't tell whether they run on Fargate or on your own servers, and refreshing the "
            "map won't tell us. The move stays held. If its tasks keep nothing on disk that they "
            "need after a restart, answering yes to question 5 clears this."
        ),
        "answer_four": "Answer the four questions on this application's page.",
        "traffic_off": (
            "We haven't read this app's traffic yet. Turn on traffic reading for this "
            "connection on the Connections page if it is off; traffic is read on the next daily "
            "run."
        ),
        "traffic_none": (
            "CloudWatch recorded none of this in the last 28 days. We read it again every day, "
            "so this clears once requests pass through the app's load balancer, API Gateway or "
            "Lambda function."
        ),
        "read_limit": (
            "This month's CloudWatch read limit is reached, so we stopped reading traffic. An "
            "admin can raise this month's CloudWatch read limit; reading resumes on the next "
            "daily run."
        ),
        "no_front_door": (
            "Nothing in front of this app records how long requests take (it has no load "
            "balancer or API Gateway), so AWS keeps no response times we could read. Putting an "
            "Application Load Balancer in front of it would let us check this."
        ),
        "aurora_settings": (
            "We don't read the database's settings yet, so check them yourself: it can't pause "
            "if, in its DB cluster parameter group, rds.logical_replication is 1 (Aurora "
            "PostgreSQL) or binlog_format is anything but OFF (Aurora MySQL), or if it has a "
            "zero-ETL integration to Amazon Redshift, or Babelfish is on and used. This option "
            "stays unchecked until we read these settings."
        ),
        "snapshot": (
            "Refresh the map from the Map page so we read this part of the app's settings again."
        ),
        "volumes": (
            "Refresh the map from the Map page while this app's servers are running, so we see "
            "which disks are attached to them."
        ),
        "scaling": (
            "Update Cloudoptics access to version 2.3.0 or later on the Connections page; "
            "scaling settings are read at the next map refresh."
        ),
        "price": "We fetch this Region's prices within a day and check again then.",
        "not_read": (
            "We don't read this setting from your account, so this option stays unchecked; "
            "nothing on your side clears it yet."
        ),
    }
)

#: The "what we couldn't see" line until question 5 is answered (``deploy_couldnt_see``,
#: plan Task 22): (item, detail).
COULDNT_SEE_REPLACEABLE = (
    "Whether a running copy can be replaced without losing data",
    "Answer question 5 to see moves that replace servers",
)

#: Questions 5 and 6 (plan Task 22, ADR-024 §6.4, A3): (question, why we ask). The web's
#: ``words.ts`` asks them with the same words (a test checks both).
QUESTIONS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "replaceable": (
            "Can any running copy of this app be replaced at any moment without losing data?",
            "Whether a server keeps data on its own disk or in memory can't be seen from settings "
            "or metrics. A wrong guess could lose data.",
        ),
        "first_request_delay": (
            "Can users wait about a second on the first request after a quiet spell?",
            "Some ways of running an app take up to a second to wake up after a quiet spell. No "
            "metric shows whether your users can wait.",
        ),
    }
)
