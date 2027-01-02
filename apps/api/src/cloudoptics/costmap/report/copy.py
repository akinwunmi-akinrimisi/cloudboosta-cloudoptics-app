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

import math
from collections.abc import Mapping
from decimal import ROUND_HALF_EVEN, Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING

from cloudoptics.costmap.report.labels import marker, slug

if TYPE_CHECKING:
    from cloudoptics.costmap.deploy.payback import PaybackRange
    from cloudoptics.costmap.deploy.types import Range
    from cloudoptics.costmap.report.pack import Pack

#: Why a move is listed rather than recommended, for the keys both the stay-and-tune cards
#: (``TUNE_REASON``) and the move cards (``REASON_TEXT``) use: one wording per key (#177 review).
SHARED_REASON: Mapping[str, str] = MappingProxyType(
    {
        "costs_more": "At today's traffic this costs more than how the app runs now.",
        "gate_failed": (
            "Our model of how this app runs today doesn't match its bill closely enough yet, so "
            "we don't recommend a change from it. It is checked again at each report; changes "
            "worked out from the bill alone still show."
        ),
        "low_confidence": "We aren't sure enough of this estimate to recommend it.",
    }
)

#: The sentence shown after "couldn't check: " or "couldn't price: ", by reason key.
REASON_TEXT: Mapping[str, str] = MappingProxyType(
    {
        **SHARED_REASON,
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
        # ADR-024 §3.3: CloudFront charges by the edge location that served each viewer.
        "edge_location": (
            "CloudFront charges by where your viewers are, and we can't tell that from your "
            "account yet, so we don't guess a price."
        ),
        "price_not_listed": "AWS lists no price for this",
        # Review #262 N6: Oracle, SQL Server and Db2 are priced by licence and edition.
        "licensed_engine": (
            "Oracle, SQL Server and Db2 databases are priced by their licence and edition, "
            "which we don't price yet."
        ),
        "price_version_partial": (
            "AWS is publishing new prices; we'll check this one again within a week"
        ),
        # Ranking (plan Task 23): why an option is listed, not recommended.
        "not_enough_history": (
            "We have less than 28 days of this app's traffic, so we can't say yet. Traffic is "
            "read every day, so this clears once 28 days are in."
        ),
        "payback_too_long": "The one-off cost of moving takes more than 12 months to pay back.",
        "lower_ranked": "Another way of running this app saves more for the effort.",
        # The daily drift check (plan Task 37): 14 days in a row at or below zero while shown.
        "traffic_changed": (
            "This app's traffic has changed and this no longer saves money, so we no longer "
            "recommend it. We keep checking it every day."
        ),
        # The report boundary (PR 11 fix round 1): the incumbent stays until the check withdraws it.
        "traffic_rechecking": "Traffic has changed; we're re-checking this recommendation.",
        "saving_not_steady": (
            "This could save money. We recommend it once the saving has held for 7 days in a "
            "row; we check it every day."
        ),
        "keeps_current": (
            "We already recommend another way of running this app, and we keep that until our "
            "daily check shows it has stopped saving money. We check this one every day too."
        ),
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
        "history": REASON_TEXT["not_enough_history"],
        # CALIB-REASON: the calibration counts an ECS service's running tasks from Container
        # Insights. "To turn on or off Container Insights, expand Monitoring, and then turn on
        # Use Container Insights" (Amazon ECS Developer Guide, Updating an Amazon ECS cluster,
        # https://docs.aws.amazon.com/AmazonECS/latest/developerguide/update-cluster-v2.html);
        # "you aren't billed for the RunningTaskCount metric ... Other metrics collected by
        # CloudWatch Container Insights are charged as custom metrics"
        # (https://docs.aws.amazon.com/AmazonECS/latest/developerguide/cloudwatch-container-insights.html);
        # both read 1 Jan 2027. The line needs 72 hours (``calibrate.MIN_POINTS``).
        "container_insights_off": (
            "Container Insights is off for this service's ECS cluster, so we can't see how many "
            "tasks ran each hour, and can't work out how much CPU each request takes. To fix "
            "it, turn it on: in the ECS console, open Clusters, choose the cluster, choose "
            "Update cluster, expand Monitoring and turn on Use Container Insights. AWS charges "
            "for most Container Insights metrics. We read it from the next daily run, and this "
            "clears once it has 72 hours of readings."
        ),
        "container_insights_new": (
            "Container Insights was turned on for this service's ECS cluster less than 72 "
            "hours ago, so we don't yet have enough hours of running tasks to work out how much "
            "CPU each request takes. It is read every day, and this clears once it has 72 hours "
            "of readings."
        ),
        # Review round 1 E2: the service itself started (or was made again under the same name)
        # less than 72 hours ago, whatever its cluster's Container Insights.
        "service_new": (
            "This ECS service started less than 72 hours ago (or was made again under the same "
            "name), so we don't yet have enough hours of it to work out how much CPU each "
            "request takes. It is read every day, and this clears once the service has run for "
            "72 hours."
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
        **SHARED_REASON,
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
        "no_saving": "Our estimate shows no saving at today's traffic.",
        "saving_uncertain": (
            "The low end of our estimate is no saving, so we don't recommend it yet."
        ),
        "conflicts": "This can't be combined with a change already recommended above.",
        "warmup_only": (
            "Your group already scales on target tracking; adding a default instance warmup "
            "makes it react to real load. We don't put an amount on that."
        ),
        "price_stale": "prices are out of date; we'll try again",
        # Review #262 B1: M23 prices the switch for one instance class's hours only.
        "aurora_mixed": (
            "This cluster's bill shows more than one instance size, or Aurora Serverless "
            "capacity, and we can only work out the storage switch for one instance size so "
            "far, so we don't show an amount."
        ),
        # Review #262 RN1: AWS charges no I/O on I/O-Optimized storage.
        "aurora_io_not_billed": (
            "This cluster uses I/O-Optimized storage, where AWS doesn't charge for I/O, so your "
            "bill doesn't show how much I/O it does and we can't work out what Standard storage "
            "would cost."
        ),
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
        "not_set": (
            "Your team day rate isn't set, so one-off costs show only what you pay AWS and there "
            "is no payback date. An admin can set it in Settings."
        ),
        "fx_rate_missing": (
            "We couldn't turn your team day rate into US dollars for this report, because no "
            "exchange rate for its currency was entered recently enough. One-off costs show "
            "only what you pay AWS and there is no payback date until a rate is entered, or "
            "you can set the day rate in US dollars in Settings."
        ),
    }
)


# --- Task 38: "Mark as done" with the team's actual engineer-days (C1) -----------------------

ACTUAL_DAYS_ONLY_DONE = "Actual engineer-days can only be given when marking a move done."

#: Why a workload has no back-test (judge (b), staff acceptance page), with what clears it.
#: Every reason names a fix that actually clears it (or says that time does).
BACKTEST_REASON: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "not_enough_history": (
            # YEAR-DEMAND: also when the front door is newer than the year (its months before
            # are unknown, never zero traffic), or nothing read shows it was there a year ago
            # (no request all year, and no other series of it: review round 1 N1).
            "We have less than 12 whole months of this workload's traffic readings: reading "
            "started later, its load balancer, API or queue is newer than that, or no reading "
            "shows it was there a year ago.",
            "Nothing to change: it is back-tested once 12 whole months of its traffic have been "
            "read. Keep traffic reading on for the account.",
        ),
        "not_billed": (
            "We found no compute line for this workload's resources in the last three "
            "months' bills.",
            "Nothing to change: it is compared once those months' bills show its compute.",
        ),
        "not_comparable": (
            "None of the last three months' bills could be compared with our model of today's "
            "setup.",
            "Each month's own reason below says why, and what clears it.",
        ),
        "couldnt_price": (
            "One of the last three months couldn't be priced.",
            "That month's own reason below says what clears it.",
        ),
        "not_modelled": (
            "This kind of workload isn't modelled yet.",
            "Nothing on your side clears it yet; it is back-tested once it is modelled.",
        ),
        "not_ready": (
            "This application has no report yet.",
            "It is back-tested after its first report, which follows the daily usage check.",
        ),
        "timeout": (
            "The back-test took too long this month.",
            "It runs again on the 1st of next month.",
        ),
        "failed": (
            "The back-test of this application stopped on an error this month.",
            "Nothing to change on your side: we look into it, and it runs again on the 1st "
            "of next month.",
        ),
    }
)

#: Why a month of the back-test was not compared (its ``month_reasons`` entry, #180 re-review
#: 1): its bill lines are read through today's map, so a month is compared only when the map
#: can see all of them. None of these says the workload wasn't running: we can't know that.
BACKTEST_MONTH_REASON: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "no_complete_bill": (
            "We have no complete day of this account's bill yet, so no month can be compared.",
            "Nothing to change: it is compared once the first complete day of the bill has "
            "been processed.",
        ),
        "bill_incomplete": (
            "That month's bill wasn't complete yet when the back-test ran: AWS was still "
            "adding its last days.",
            "Nothing to change: the month is compared next month, once its bill is complete.",
        ),
        "map_older": (
            "Our map of this application is older than that month, so it can't see instances "
            "replaced since it was drawn.",
            "Nothing to change: the month is compared once the map is refreshed.",
        ),
        "lines_not_mapped": (
            "Part of this workload was billed that month under an id our map doesn't connect "
            "to it, so that month's bill for it can't be read in full.",
            "Nothing to change on your side: the month is compared once the map connects "
            "those bill lines to the workload.",
        ),
        "ecs_tasks": (
            "An ECS service is billed per task, under task ids that change with every "
            "deployment and scale-out; our map only knows today's tasks, so most of that "
            "month's bill can't be read for it.",
            "Nothing to change on your side: ECS services aren't back-tested yet.",
        ),
        "ids_not_checked": (
            "We haven't confirmed that the bill names this kind of resource the same way "
            "over the months, so that month's bill can't be read for it reliably.",
            "Nothing to change on your side: it is back-tested once we have.",
        ),
        "function_ids_changed": (
            "That month the function was billed under a version or alias our map doesn't "
            "know, so part of that month's bill can't be read for it.",
            "Nothing to change: the month leaves the back-test as new months come in.",
        ),
        "instances_unseen": (
            "The Auto Scaling group had more instances that month (in service, starting, "
            "stopping, in Standby or in its warm pool) than our map knows today, or its group "
            "metrics weren't stored, so some of that month's instance lines can't be read.",
            "A month is compared when the group never ran more instances than it has now. "
            "Turn on group metrics collection for the group (EC2 console, Auto Scaling "
            "groups, Monitoring) so we can see it.",
        ),
        "counts_over_limit": (
            "That month we didn't read the Auto Scaling group's instance counts: reading them "
            "would have gone over this connection's monthly CloudWatch read limit, so we can't "
            "tell whether all of that month's instance lines are in the bill we read.",
            "Ask an admin to raise the monthly read limit (Traffic reading is on, then Raise the "
            "limit). The counts are read again from the next run, and the month is compared "
            "once they cover it.",
        ),
        "instances_changed": (
            "An instance running now was first billed during or after that month (it was "
            "launched or replaced then), so the bill of what ran before it can't be read.",
            "Nothing to change: a month is compared when the instances running now were "
            "already running when it began. Stopping and starting them doesn't matter.",
        ),
    }
)

#: Why a month of the back-test couldn't be priced (its ``reason_key``, #180 review I4), with
#: what clears it. ``backtest_price_reason`` maps the price lookup reasons to one entry.
BACKTEST_PRICE_REASON: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "calibration": (
            "There wasn't enough CPU and traffic history before that month to fit how much "
            "CPU a request uses.",
            "Nothing to change: it is back-tested once four weeks of both are stored before "
            "the months compared.",
        ),
        "price_mapping": (
            "That month's bill didn't match today's list prices: AWS may have changed the "
            "price since then.",
            "If this application's report passes its own price check, it clears as that month "
            "leaves the back-test; otherwise it clears when the report's price check passes.",
        ),
        "list_cost_missing": (
            "That month's bill has no list prices to compare with.",
            "Reload that month's bill (Settings, Connections, Reload bills).",
        ),
        "unmapped_driver": (
            "Our model charges for something that month's bill doesn't show.",
            "Nothing to change on your side: it clears when we map that charge.",
        ),
        "unmatched_lines": (
            "That month's bill has lines for this workload we don't model yet.",
            "Nothing to change on your side: it clears when we model those lines.",
        ),
        "price_lookup": (
            "We couldn't look up a list price that month needs.",
            "Nothing to change on your side: it clears after the weekly price refresh.",
        ),
        "not_modelled": (
            "Our model couldn't simulate that month's traffic for this setup.",
            "Nothing to change on your side: it clears when the model covers it.",
        ),
        "other": (
            "That month couldn't be priced.",
            "Nothing to change on your side: we look into it, and it runs again next month.",
        ),
    }
)
#: The price lookup reasons (``options.rates.CouldntPrice``) and the simulated price that
#: couldn't be worked out.
PRICE_LOOKUP_KEYS = frozenset(
    {
        "no_sku",
        "many_skus",
        "region_missing",
        "stale",
        "refresh_failed",
        "tiered",
        "edge_location",
        "licensed_engine",
        "couldnt_price",
    }
)


def backtest_price_reason(key: str | None) -> tuple[str, str]:
    """The text and fix for a back-test month's ``reason_key``."""
    if key in PRICE_LOOKUP_KEYS:
        return BACKTEST_PRICE_REASON["price_lookup"]
    return BACKTEST_PRICE_REASON.get(key or "other", BACKTEST_PRICE_REASON["other"])


#: Why Compute Optimizer could not be compared for an account (judge (c)), with the fix.
CO_ACCOUNT_REASON: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "Inactive": (
            "This account hasn't opted in to AWS Compute Optimizer.",
            "Opt the account in, in the Compute Optimizer console (free; its enhanced metrics "
            "are paid). The next monthly check compares it.",
        ),
        "Pending": (
            "AWS Compute Optimizer is still enrolling this account.",
            "Nothing to change: the next monthly check compares it once enrolment finishes.",
        ),
        "Failed": (
            "AWS Compute Optimizer couldn't enrol this account.",
            "Opt the account in again in the Compute Optimizer console.",
        ),
        # ``unknown`` enrolment, split by cause (#180 review I4: ``unknown_reason``; the same
        # keys say why a single Region of an account wasn't read, ``regions_unread``).
        "no_resource_access": (
            "We couldn't ask Compute Optimizer about this account: Cloudoptics has no resource "
            "access there.",
            "Give Cloudoptics resource access in this account: the single Cloudoptics stack adds "
            "it (Settings, Connections). The next monthly check asks again.",
        ),
        "assume_failed": (
            "We couldn't sign in to the Cloudoptics resource role in this account.",
            "Check the Cloudoptics stack is still deployed in this account and its status is "
            "healthy (Settings, Connections). The next monthly check asks again.",
        ),
        "access_denied": (
            "The Cloudoptics resource role in this account wasn't allowed to ask Compute "
            "Optimizer. Its stack may be older than version 2.0.4, or a service control policy "
            "or the role's permissions boundary may deny it.",
            "Update the Cloudoptics stack in this account to the current version (Settings, "
            "Connections). If it is current, check that no service control policy or "
            "permissions boundary denies compute-optimizer:Get* to the role. The next monthly "
            "check asks again.",
        ),
        "throttled": (
            "AWS asked us to slow down while we read Compute Optimizer.",
            "Nothing to change: we try again next month.",
        ),
        "timeout": (
            "Reading Compute Optimizer took too long this month.",
            "Nothing to change: we try again next month.",
        ),
        "read_failed": (
            "Compute Optimizer didn't answer for this account this month.",
            "Nothing to change: we try again next month.",
        ),
        "internal_error": (
            "Our own check stopped on an error while reading Compute Optimizer for this "
            "account this month.",
            "Nothing to change on your side: we look into it, and it runs again next month.",
        ),
    }
)


# --- Number formatters (plan Task 25, named as Task 26 specifies: the evidence pack's numbers are
# strings, so the wording validator compares strings and never re-formats a number) ---------
#
# #185 review fix round 1, 5: a value takes the style of what it rounds to (99.995 is "$100"
# like 100), no "-$0.00", one style across a range, a tiny payback is "under 0.1 months", never
# scientific notation, and NaN or infinity is refused (ValueError), never printed.

_CENT = Decimal("0.01")
_TENTH = Decimal("0.1")
#: A range shows whole dollars when every value rounds to at least this, else cents throughout.
WHOLE_DOLLARS_FROM = Decimal(10)
#: The shortest payback said as a number; anything shorter is "under 0.1 months".
MIN_MONTHS = Decimal("0.1")


def _finite(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("a formatted number must be finite")
    return value


def _dollars(value: Decimal, step: Decimal) -> str:
    q = _finite(value).quantize(step, rounding=ROUND_HALF_EVEN)
    sign = "-" if q < 0 else ""  # a negative zero is not below 0: never "-$0.00"
    body = f"{abs(q):,.0f}" if step == 1 else f"{abs(q):,.2f}"
    return f"{sign}${body}"


def fmt_money(usd: Decimal) -> str:
    """US dollars and cents: "$1,234.56"."""
    return _dollars(usd, _CENT)


def fmt_range_parts(r: Range) -> tuple[str, str, str]:
    """P10, P50 and P90 of a range in the range's one style: whole dollars when every value
    rounds to at least ``WHOLE_DOLLARS_FROM``, else cents for all three."""
    values = (_finite(r.p10), _finite(r.p50), _finite(r.p90))
    cents = [abs(v.quantize(_CENT, rounding=ROUND_HALF_EVEN)) for v in values]
    step = Decimal(1) if min(cents) >= WHOLE_DOLLARS_FROM else _CENT
    lo, mid, hi = (_dollars(v, step) for v in values)
    return lo, mid, hi


def fmt_range(r: Range) -> str:
    """A monthly range: "$40 to $95 a month, likely $70"."""
    lo, mid, hi = fmt_range_parts(r)
    return f"{lo} to {hi} a month, likely {mid}"


def fmt_months(value: Decimal | None) -> str:
    """Payback months to one decimal place: "3.2 months", "1.0 month", "under 0.1 months";
    ``None`` is "doesn't pay back"."""
    if value is None:
        return "doesn't pay back"
    q = _finite(value).quantize(_TENTH, rounding=ROUND_HALF_EVEN)
    if q < MIN_MONTHS:
        return "under 0.1 months"
    text = format(q, "f")
    return f"{text} month" if q == 1 else f"{text} months"


def fmt_payback(p: PaybackRange) -> str:
    """A payback range: "1.5 to 6.0 months, likely 3.2 months"; "… or longer" when P90 never
    pays back, and "doesn't pay back" when P50 doesn't. A range whose P10 and P90 read the same
    is said once: "about 1.0 month" (#185 fix round 2), or "under 0.1 months"."""
    if p.p50 is None:
        return "doesn't pay back"
    if p.p90 is None:
        return f"{fmt_months(p.p10)} or longer, likely {fmt_months(p.p50)}"
    hi = fmt_months(p.p90)
    if fmt_months(p.p10) == hi:
        return hi if hi.startswith("under") else f"about {hi}"
    lo = fmt_months(p.p10)
    if not lo.startswith("under"):
        lo = lo.split(" ")[0]  # "1.5 to 6.0 months": the unit once
    return f"{lo} to {hi}, likely {fmt_months(p.p50)}"


def fmt_pct(x: Decimal) -> str:
    """A share (0 to 1) as a whole percentage: "12%"."""
    q = (_finite(Decimal(x)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_EVEN)
    if q == 0:
        q = abs(q)
    return f"{q}%"


def fmt_number(value: float) -> str:
    """A measured value to three significant figures, never in scientific notation: "0.512",
    "1,230", "0.0000123"."""
    if not math.isfinite(value):
        raise ValueError("a formatted number must be finite")
    if value == 0:
        return "0"
    d = Decimal(f"{value:.3g}")
    if abs(d) >= 1000:
        return f"{d:,.0f}"
    text = format(d, "f")
    return text


def fmt_days(t: tuple[float, float, float]) -> str:
    """Effort: "about 10 engineer-days (5 to 20), our estimate"."""
    low, likely, high = t
    unit = "engineer-day" if fmt_number(likely) == "1" else "engineer-days"
    return (
        f"about {fmt_number(likely)} {unit} ({fmt_number(low)} to {fmt_number(high)}), our estimate"
    )


def fmt_k(k: float) -> str:
    """A traffic multiple: "3.2 times today's traffic"."""
    return f"{fmt_number(k)} times today's traffic"


def fmt_weekend(ratio: float) -> str:
    """The weekend's traffic against the weekdays' (``weekend_ratio`` is weekend mean over
    weekday mean): "30% more at weekends", "60% less at weekends", "the same at weekends"."""
    if not math.isfinite(ratio):
        raise ValueError("a formatted number must be finite")
    pct = (Decimal(str(abs(ratio - 1.0))) * 100).quantize(Decimal(1), rounding=ROUND_HALF_EVEN)
    if pct == 0:
        return "the same at weekends"
    return f"{pct}% {'more' if ratio > 1 else 'less'} at weekends"


# --- The report's template text (plan Task 26; ADR-023 §10.4) ---------------------------------
#
# Every section of the report has template text, built only from the customer evidence pack
# (``report.pack``): the wording shown when Claude is off, fails or writes something the
# validator (``report.validate``) rejects. A number is always one of the pack's own strings, a
# sentence with a number cites the fact or plan item it comes from (``[F-…]``, ``[P-…]``) before
# its full stop, and a part of the application is named only by its marker (``[[database 2]]``),
# so template text passes the same validator Claude's does. An item being checked by
# Cloudboosta is named, never given a number.

#: Words the report never uses (S45): ours, or jargon a customer shouldn't have to know.
BANNED_WORDS = ("FinOps", "topology", "allocation key", "showback", "Monte Carlo", "P50")

#: The weekly digest's drift lines (plan Task 37; ADR-024 §7): at most one per application.
DRIFT_TITLE = "Applications"
DRIFT_SAVING = (
    "Your {application} app's traffic has changed: running it another way would now cost "
    "about {amount} less a month."
)
DRIFT_CHECKING = (
    "Your {application} app's traffic has changed: Cloudboosta is checking whether running it "
    "another way would now cost less."
)

#: A recommended option the customer can't see yet (``report.pack``): named, never numbered.
BEING_CHECKED = "being_checked"
SUMMARY = "summary"
WHY = "why:"
NOTHING_TO_RECOMMEND = "We have nothing to recommend for this application yet."
BEING_CHECKED_TEXT = "A recommendation for {label} is being checked by Cloudboosta [{pid}]."
COULDNT_SEE_SUMMARY = "Some things we couldn't see are listed under What we couldn't see"


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _text_of(item: Mapping[str, object], key: str) -> str | None:
    """The ``text`` of a formatted range, payback or effort in a pack item."""
    part = item.get(key)
    return _str(part.get("text")) if isinstance(part, Mapping) else None


#: Fact id prefixes of facts about one part of the application; the label's slug follows.
PART_FACTS = ("F-cost-", "F-profile-", "F-breakeven-")


def _owner(cid: str, pack: Pack) -> tuple[str, str] | None:
    """The label, and its slug, of the part a plan or fact id is about: ``P-<slug>-…``,
    ``F-cost-<slug>``, ``F-profile-<slug>-…`` or ``F-breakeven-<slug>-…``, the longest slug
    that fits. None for a fact about the whole application (``F-gate-eps``, ``F-couldnt-…``,
    ``F-price-…``, ``F-answer-…``, ``F-commitment-…``) and for an id naming no label."""
    if cid.startswith("P-"):
        rest = cid.removeprefix("P-")
    else:
        prefix = next((p for p in PART_FACTS if cid.startswith(p)), None)
        if prefix is None:
            return None
        rest = cid.removeprefix(prefix)
    best: tuple[str, str] | None = None
    for label in {*pack.labels.by_id.values(), *(lb for lb, _ in pack.labels.legend)}:
        s = slug(label)
        if (rest == s or rest.startswith(f"{s}-")) and (best is None or len(s) > len(best[1])):
            best = (label, s)
    return best


def label_of(cid: str, pack: Pack) -> str | None:
    """The label of the part fact or plan id ``cid`` is about (``_owner``), or None."""
    owner = _owner(cid, pack)
    return owner[0] if owner is not None else None


def _summary(pack: Pack) -> str:
    """The overview. A sentence that names a part (``[[label]]``) never holds a number: the
    numbers follow in a sentence of their own that names no part (validator rules)."""
    lines: list[str] = []
    eps = _str(pack.facts.get("F-gate-eps"))
    if eps is not None:
        lines.append(
            f"Our model of how this application runs today differs from its bill by {eps} "
            "[F-gate-eps]."
        )
    advised = False
    for pid, raw in sorted(pack.items.items()):
        if not isinstance(raw, Mapping):
            continue
        named = _owner(pid, pack)
        if named is None:
            continue
        label = marker(named[0])
        status = raw.get("status")
        if status == BEING_CHECKED:
            lines.append(BEING_CHECKED_TEXT.format(label=label, pid=pid))
            advised = True
            continue
        if status != "recommended":
            continue
        advised = True
        title = _str(raw.get("title"))
        if raw.get("kind") == "move":
            what = f"a change to how it runs ({title})" if title else "a change to how it runs"
        else:
            what = f"moving to {title}" if title else "moving it"
        lines.append(f"For {label}, we recommend {what} [{pid}].")
        saving = _text_of(raw, "saving_month")
        if saving is not None:
            lines.append(f"This could save {saving} [{pid}].")
    if not advised:
        lines.append(NOTHING_TO_RECOMMEND)
    couldnt = sorted(k for k in pack.facts if k.startswith("F-couldnt-"))
    if couldnt:
        lines.append(COULDNT_SEE_SUMMARY + " " + "".join(f"[{k}]" for k in couldnt) + ".")
    return " ".join(lines)


def _profile_lines(pack: Pack, s: str) -> list[str]:
    lines: list[str] = []
    cost = _str(pack.facts.get(f"F-cost-{s}"))
    if cost is not None:
        lines.append(f"Today this part costs {cost} a month [F-cost-{s}].")
    req = _str(pack.facts.get(f"F-profile-{s}-req-month"))
    if req is not None:
        lines.append(f"It handles {req} requests a month [F-profile-{s}-req-month].")
    weekend = _str(pack.facts.get(f"F-profile-{s}-weekend-ratio"))
    if weekend is not None:
        lines.append(f"Its traffic is {weekend} [F-profile-{s}-weekend-ratio].")
    cpu = _str(pack.facts.get(f"F-profile-{s}-cpu-avg"))
    if cpu is not None:
        lines.append(f"Its servers use {cpu} of their CPU on average [F-profile-{s}-cpu-avg].")
    return lines


def _breakeven_lines(pack: Pack, pid: str) -> list[str]:
    fid = f"F-breakeven-{pid.removeprefix('P-')}"
    fact = pack.facts.get(fid)
    if not isinstance(fact, Mapping):
        return []
    state = fact.get("state")
    if state == "always_alt":
        return [f"The move stays cheaper than today at every traffic level we checked [{fid}]."]
    lines: list[str] = []
    crossings = fact.get("crossings")
    for c in crossings if isinstance(crossings, list) else []:
        if not isinstance(c, Mapping) or _str(c.get("text")) is None:
            continue
        if c.get("alt_cheaper_above"):
            lines.append(f"The move is cheaper than today above {c['text']} [{fid}].")
        else:
            lines.append(f"The move stops being cheaper than today above {c['text']} [{fid}].")
    return lines


def _why(pack: Pack, pid: str) -> str:
    """Why we recommend ``pid``. As in ``_summary``, the part is named in a sentence with no
    number."""
    raw = pack.items.get(pid)
    named = _owner(pid, pack)
    if not isinstance(raw, Mapping) or named is None or raw.get("status") == BEING_CHECKED:
        raise KeyError(pid)
    label, s = marker(named[0]), named[1]
    title = _str(raw.get("title"))
    lines: list[str] = []
    if raw.get("kind") == "move":
        what = f"a change to how {label} runs" + (f" ({title})" if title else "")
    else:
        what = f"moving {label} to {title}" if title else f"moving {label}"
    lines.append(f"We recommend {what} [{pid}].")
    saving = _text_of(raw, "saving_month")
    if saving is not None:
        lines.append(f"This could save {saving} [{pid}].")
    lines += _profile_lines(pack, s)
    lines += _breakeven_lines(pack, pid)
    payback = _text_of(raw, "payback")
    if payback is not None:
        if payback.startswith("doesn't"):
            lines.append(f"The one-off cost of moving doesn't pay back [{pid}].")
        else:
            lines.append(f"The one-off cost of moving pays back in {payback} [{pid}].")
    effort = _text_of(raw, "effort_days")
    if effort is not None:
        lines.append(f"Moving takes {effort} [{pid}].")
    confidence = _str(raw.get("confidence"))
    if confidence is not None:
        lines.append(f"We have {confidence} confidence in this estimate [{pid}].")
    return " ".join(lines)


def template_text(section_id: str, pack: Pack) -> str:
    """Plain-words text for a section of ``pack`` (``summary`` or ``why:<P-id>``), with
    ``[F-…]``/``[P-…]`` citations, built only from the pack. KeyError for a section the pack
    hasn't got."""
    if section_id not in pack.sections:
        raise KeyError(section_id)
    if section_id == SUMMARY:
        return _summary(pack)
    return _why(pack, section_id.removeprefix(WHY))


# --- The report and review screens (plan Task 27) ------------------------------------------------

#: The gate line on the moves and options screens, by ``gate.status`` (``{eps}`` a percentage).
GATE_TEXT: Mapping[str, str] = MappingProxyType(
    {
        "pass": "Our model of how this application runs today is within {eps} of its bill.",
        "fail": SHARED_REASON["gate_failed"],
        "not_judged": (
            "We couldn't yet check our model of how this application runs against its bill, so "
            "we don't recommend a change from it yet. Changes worked out from the bill alone "
            "still show."
        ),
    }
)
#: What a recommended option that needs our review says, before and after (FQ1).
BEING_CHECKED_LABEL = "Being checked by Cloudboosta"
REVIEWED_LABEL = "Reviewed by Cloudboosta"
#: A recommendation Cloudboosta's technical lead rejected, while the rejection stands under its
#: decision key (#192 review; founder-changeable): not a recommendation, shown with no number.
REJECTED_LABEL = "Not recommended after Cloudboosta's review"
REJECTED_TEXT = "Cloudboosta reviewed moving {label} to {title} and doesn't recommend it."
#: How to read a range (``ReportView.rangeLegend``). What each label stands for (names off)
#: is data, ``ReportView.legend`` rows of label and name, never one sentence to split.
RANGE_LEGEND = (
    "Each range shows a low, a likely and a high amount: our estimate is likely to fall "
    "between the low and the high."
)
#: Why the break-even view shows no 12-week traffic range, by the stored range's ``reason``
#: (ADR-024 §4.5.1; ``deploy.traffic``), shown under the chart instead of the range.
RANGE12W_WHY: Mapping[str, str] = MappingProxyType(
    {
        "history": (
            "Not enough history yet to show your last 12 weeks: "
            "we need 4 weeks of readings in a row."
        ),
        "readings_behind": "Your last 12 weeks show once our newest traffic readings are in.",
        "no_traffic_today": "Your last 12 weeks can't show: there is no traffic today to compare.",
    }
)
NO_TUNE = "We have no change to recommend to how this application runs today."
NO_OTHER_WAYS = "We have no other way of running this application to recommend yet."
NOTHING_UNSEEN = "We could see everything we needed for this report."
APPENDIX_PRICE = "Prices for {service} are from the AWS Price List, version {version}."
APPENDIX_ANSWER = "Your answer to {question}: {answer}."
#: A staff decision the latest report no longer supports (plan Task 27, a stale approval).
REVIEW_STALE = (
    "This recommendation changed after it was queued for review, so this decision was not "
    "recorded. It will be in the queue again under its new figures."
)
REVIEW_DECIDED = "This review has already been decided or replaced."
REVIEW_NOTE_NEEDED = "A rejection needs a note."

# "Ask Cloudboosta to build this" (plan Task 28, X6, FQ3).
BUILD_ITEM_NOT_FOUND = "Item not found"
BUILD_NOT_ADVISED = (
    "Cloudboosta can only build what we advise now: this isn't recommended or listed in the "
    "latest report."
)
BUILD_REQUEST_STATUS = "This request is already {status}."
#: A build request for an option Cloudboosta rejected under its current key (#199 review).
BUILD_REJECTED = "Cloudboosta reviewed this and doesn't recommend it, so we won't build it."
#: A request whose item's open request was closed while it was being made (not under the lock).
BUILD_REQUEST_RACE = "A request for this changed just now. Try again."
#: A build request for an option the daily drift check withdrew (``rank.TRAFFIC_CHANGED``): the
#: customer reads it listed with the "traffic_changed" reason above, so the answer says the same.
BUILD_WITHDRAWN = (
    "This app's traffic has changed and this no longer saves money, so we no longer recommend "
    "it. Cloudboosta can talk it through with you."
)


def plain_labels(text: str, pack: Pack) -> str:
    """``text`` with each ``[[label]]`` marker of the pack's labels as the plain label."""
    from cloudoptics.costmap.report.labels import MARKER

    known = {*pack.labels.by_id.values(), *(lb for lb, _ in pack.labels.legend)}
    return MARKER.sub(lambda m: m.group(1) if m.group(1) in known else m.group(0), text)


def how_it_runs_text(pack: Pack) -> str:
    """Each part's measured profile and cost, from the pack's facts, in label order."""
    lines: list[str] = []
    for label in sorted({lb for lb, _ in pack.labels.legend}):
        part = _profile_lines(pack, slug(label))
        if part:
            lines.append(f"{marker(label)}:")
            lines += part
    return " ".join(lines)


def tune_text(pack: Pack) -> str:
    """The recommended changes to how the application runs today, with their savings."""
    lines: list[str] = []
    for pid, raw in sorted(pack.items.items()):
        if not isinstance(raw, Mapping) or raw.get("kind") != "move":
            continue
        if raw.get("status") != "recommended":
            continue
        named = _owner(pid, pack)
        if named is None:
            continue
        title = _str(raw.get("title")) or "a change to how it runs"
        lines.append(f"For {marker(named[0])}, we recommend {title} [{pid}].")
        saving = _text_of(raw, "saving_month")
        if saving is not None:
            lines.append(f"This could save {saving} [{pid}].")
    return " ".join(lines) if lines else NO_TUNE


def being_checked_lines(pack: Pack) -> list[str]:
    """One line for each recommended option the customer can't see yet: named, no number."""
    out: list[str] = []
    for pid, raw in sorted(pack.items.items()):
        if not isinstance(raw, Mapping) or raw.get("status") != BEING_CHECKED:
            continue
        named = _owner(pid, pack)
        if named is not None:
            out.append(BEING_CHECKED_TEXT.format(label=marker(named[0]), pid=pid))
    return out


def appendix_text(pack: Pack) -> str:
    """The Price List versions the report used, then the application's answers."""
    lines: list[str] = []
    for fid, value in sorted(pack.facts.items()):
        if fid.startswith("F-price-") and isinstance(value, str):
            service = fid.removeprefix("F-price-")
            lines.append(APPENDIX_PRICE.format(service=service, version=value))
    for fid, value in sorted(pack.facts.items()):
        if fid.startswith("F-answer-") and isinstance(value, str):
            question = fid.removeprefix("F-answer-").replace("-", " ")
            lines.append(APPENDIX_ANSWER.format(question=question, answer=value))
    return " ".join(lines)
