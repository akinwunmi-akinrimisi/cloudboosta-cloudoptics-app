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
        # Ranking (plan Task 23): why an option is listed, not recommended.
        "costs_more": "At today's traffic this costs more than how the app runs now.",
        "gate_failed": (
            "Our model of how the app runs today doesn't match its bill closely enough, so we "
            "don't recommend a move yet. It is checked again at each report."
        ),
        "not_enough_history": (
            "We have less than 28 days of this app's traffic, so we can't say yet. Traffic is "
            "read every day, so this clears once 28 days are in."
        ),
        "low_confidence": "We aren't sure enough of this estimate to recommend it.",
        "payback_too_long": "The one-off cost of moving takes more than 12 months to pay back.",
        "lower_ranked": "Another way of running this app saves more for the effort.",
        # AWS: "we do not plan to introduce new features" to App Runner (fetched 22 Dec 2026,
        # https://docs.aws.amazon.com/apprunner/latest/dg/apprunner-availability-change.html).
        "status_driven": (
            "AWS doesn't plan to add new features to App Runner, so this move is shown even "
            "though it costs more."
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
            "We won't offer this until we read these settings. If you plan it yourself, first "
            "check: the database can't pause if, in its DB cluster parameter group, "
            "rds.logical_replication is 1 (Aurora PostgreSQL) or binlog_format is anything but "
            "OFF (Aurora MySQL), or if it has a zero-ETL integration to Amazon Redshift, or "
            "Babelfish is on and used."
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

#: Re-platform options (plan Task 23): the sentence after "couldn't check: " for a reason that is
#: neither a veto's nor one of ``VETO_FIX``'s, by key. Each says what clears it, or that nothing
#: on the customer's side does yet.
REPLATFORM_COULDNT_CHECK: Mapping[str, str] = MappingProxyType(
    {
        "scaling_settings": VETO_FIX["scaling"],
        "unit_size": VETO_FIX["snapshot"],
        "task_size": VETO_FIX["snapshot"],
        "capacity_history": REASON_TEXT["capacity_history"],
        "history": (
            "Less than 28 days of traffic history. Traffic is read every day, so this clears "
            "once 28 days are in."
        ),
        "cpu": (
            "CloudWatch had no CPU readings for these servers in the last 28 days. CPU is read "
            "every day, so this clears once the servers have run with CPU readings."
        ),
        "scaling_metric": (
            "We can't model scaling on this app's scaling metric yet, so this isn't priced; "
            "nothing on your side clears it yet."
        ),
        "not_modelled": (
            "We don't work out the cost of this kind of move yet, so it isn't priced here; "
            "nothing on your side clears it yet."
        ),
        "lambda_memory": (
            "We couldn't work out this function's memory from its bill. It is worked out again "
            "at each report from the last 30 days of the bill, once the bill shows the "
            "function's compute time."
        ),
        "present_discount": (
            "You hold a Savings Plan or Reserved Instance, and we haven't read what it saves "
            "this app today from your bill, so the saving would favour the move. This clears "
            "once the report reads this app's lines in your bill export."
        ),
        "task_too_large": (
            "No Fargate task size holds the memory of one of this app's servers: the largest "
            "has 244 GB. Running it on servers with at most 244 GB of memory each would let us "
            "check this."
        ),
    }
)

#: M25 keeps the load balancer's cost while we can't see whether anything else uses it
#: (``node.alb_sole_user`` unknown; #177 review minor 1).
ALB_MAY_GO = (
    "We kept your load balancer's cost in this estimate because we couldn't see whether "
    "anything else uses it. If nothing else does, you can remove it and save that too."
)

#: A caveat that starts above today's traffic (#174 review round 2, 4): ``k`` is the traffic
#: multiple, ``line`` the caveat's "before you move" line.
AT_MORE_TRAFFIC = "At more than {k} times today's traffic: {line}"


def status_driven_text(more_usd: str) -> str:
    """M31 when it costs more (ADR-024 §4.9): the difference stated, in dollars a month."""
    return (
        f"This costs about ${more_usd} a month more than today. AWS doesn't plan to add new "
        "features to App Runner, so the move is shown anyway."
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

#: Stay-and-tune moves (plan Task 19, ADR-024 §5): why a move is listed rather than recommended,
#: or what to do so we can check it, by reason key. ``deploy/tune.py`` also uses ``REASON_TEXT``
#: (the present's and the profile's reasons) and ``VETO_FIX`` (a fact we couldn't read).
TUNE_REASON: Mapping[str, str] = MappingProxyType(
    {
        "gate_failed": (
            "Our model of how this app runs today isn't close enough to its bill yet, so we "
            "don't estimate this change. Changes worked out from the bill alone still show."
        ),
        "not_enough_traffic": (
            "There wasn't enough traffic in the last 28 days to tell how much work each request "
            "takes. We read traffic again every day, so this clears once requests pass through "
            "the app's load balancer or API Gateway."
        ),
        "boot_time": (
            "We couldn't check how long your servers take to start. Set a default instance "
            "warmup on the Auto Scaling group, or update Cloudoptics access to version 2.3.0 or "
            "later on the Connections page so we read the group's recent launches; both are "
            "read at the next map refresh."
        ),
        "forecast_first": (
            "Turn on predictive scaling in forecast-only mode first; it changes nothing on its "
            "own. We show a saving only after its forecast has followed your traffic for 7 days "
            "within 20%. We don't read those forecasts yet, so this card shows no amount for now."
        ),
        "bill": (
            "This part of your bill hasn't been read yet. It fills in at the next daily cost "
            "update."
        ),
        "costs_more": "Our estimate is that this would cost more, not less.",
        "no_saving": "Our estimate shows no saving at today's traffic.",
        "saving_uncertain": (
            "The low end of our estimate is no saving, so we don't recommend it yet."
        ),
        "low_confidence": "We aren't confident enough in this estimate to recommend it.",
        "conflicts": "This can't be combined with a change already recommended above.",
        "warmup_only": (
            "Your group already scales on target tracking; adding a default instance warmup "
            "makes it react to real load. We don't put an amount on that."
        ),
        "not_read_yet": (
            "We don't read this setting from your account yet, so we can't work this change "
            "out. There is nothing to change on your side."
        ),
        "price_stale": "prices are out of date; we'll try again",
        "price_ambiguous": (
            "AWS lists more than one price for this; we'll show it once our price mapping is "
            "checked"
        ),
    }
)

#: "Before you move" lines of the tune moves (plan Task 19), by key. ``{ends}`` is a date.
TUNE_BEFORE: Mapping[str, str] = MappingProxyType(
    {
        "commitment": (
            "You hold a reservation or Savings Plan that won't cover the changed servers. Our "
            "estimate takes its unused part off the saving each month until it ends on {ends}."
        ),
        "commitment_unknown": (
            "We couldn't see how much of your reservations or Savings Plans this app uses, so "
            "our estimate assumes the most it could leave unused."
        ),
        "warmup_fallback": (
            "We used the group's default instance warmup as its start time, because we "
            "couldn't see a recent launch; the real start time may be longer."
        ),
        "spot_base": (
            "Keep at least the On-Demand base running; Spot servers above it can be taken back "
            "with two minutes' notice."
        ),
        "aurora_to_io": (
            "You can switch from Aurora Standard to I/O-Optimized once every 30 days. Switching "
            "back to Standard is allowed at any time. Servers with local NVMe storage restart "
            "when you switch."
        ),
        "aurora_to_standard": (
            "Switching from I/O-Optimized back to Standard is allowed at any time, but you can "
            "then switch to I/O-Optimized again only once every 30 days. Servers with local NVMe "
            "storage restart when you switch."
        ),
        "eks_upgrade": (
            "Upgrade one minor version at a time, then the node groups. An in-place upgrade can "
            "be rolled back to the previous version within 7 days."
        ),
        "bill_figure": (
            "This amount is one figure worked out from the last 30 days of your bill, not a range."
        ),
        "t4g_unlimited": (
            "T4g servers start in unlimited credit mode. If their average CPU over a day stays "
            "above the baseline, AWS charges for the extra credits; set the credit option to "
            "standard if you want a fixed hourly price."
        ),
        "graviton_test": (
            "Build and test the app for Arm (Graviton) before you switch; run both side by side "
            "for a few days."
        ),
    }
)


#: Why a report has no day rate in US dollars (``deploy_jobs.DayRate.reason``; #176 review).
DAY_RATE_REASON: Mapping[str, str] = MappingProxyType(
    {
        "fx_rate_missing": (
            "We couldn't turn your team day rate into US dollars for this report, because no "
            "exchange rate for its currency was entered recently enough. One-off costs show "
            "only what you pay AWS and there is no payback date until a rate is entered, or "
            "you can set the day rate in US dollars in Settings."
        ),
    }
)
