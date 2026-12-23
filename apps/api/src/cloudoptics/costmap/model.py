"""What a collector returns, and the one way collectors call AWS (ADR-023 sections 1 and 3).

Collectors take ready boto3 clients (built per Region from the tenant's own assumed session) and
return ``Collected``: node records plus a coverage verdict for every call they made. Nothing here
touches a database, creates a client, sleeps or retries: retries are the SDK's (``CLIENT_CONFIG``).
A failed call is recorded, never raised, so one denied permission cannot sink a whole snapshot.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError

log = logging.getLogger(__name__)

Coverage = Literal["ok", "denied", "throttled", "error", "not_called", "not_available"]

# ADR-024 section 9: whether one scaling read (``map_scaling_config.source``) answered for a
# node. ``denied``: the map role was refused (2.3.0 not rolled out to that account yet);
# ``not_called``: no answer (the role could not be assumed, or the call failed or was
# throttled: couldn't check); ``template_too_old``: the stack is below 2.3.0, nothing was called.
ScalingCoverage = Literal["ok", "denied", "not_called", "template_too_old"]
# Why a ``not_called`` read was not made, when that is known before calling: ``lmi_unknown``,
# the map role cannot tell whether a function is a Lambda Managed Instances one;
# ``qualifier_invalid``, the qualifier is not one GetFunctionScalingConfig accepts;
# ``ecs_short_arn``, an ECS service with the old ARN format (no cluster) and no stored
# ``clusterArn`` either, which cannot be matched
# to its Application Auto Scaling target; ``arn_unreadable``, another node whose ARN gives no
# target key.
ScalingReason = Literal["lmi_unknown", "qualifier_invalid", "ecs_short_arn", "arn_unreadable"]


@dataclass(frozen=True)
class ScalingRow:
    """One ``map_scaling_config`` row: a node's allow-listed scaling settings from one read."""

    node_id: str
    source: str
    config: dict[str, Any]
    coverage: ScalingCoverage
    reason: ScalingReason | None = None


# Stop following tokens after this many pages in one call, so a service that never ends cannot
# hold a job (S7: bounded work per run).
MAX_PAGES = 500

# ADR-023 section 3 node kinds, the group kinds, and the raw kinds stage 2 reads.
KINDS: frozenset[str] = frozenset(
    {
        "ec2_instance",
        "ebs_volume",
        "alb",
        "nlb",
        "target_group",
        "nat_gateway",
        "igw",
        "vpce_gateway",
        "vpce_interface",
        "rds_instance",
        "rds_cluster",
        "elasticache",
        "lambda",
        "ecs_service",
        "eks_cluster",
        "eks_nodegroup",
        "apigw_rest",
        "apigw_http",
        "cloudfront",
        "s3_bucket",
        "dynamodb_table",
        "sqs_queue",
        "sns_topic",
        "route53_zone",
        "other",
        "vpc",
        "az",
        "subnet",
        "route_table",
        "security_group",
        "eni",
        "eigw",
        "vpc_peering",
        "tgw_attachment",
        "listener",
        "listener_rule",
        "event_source_mapping",
        "db_subnet_group",
        "cache_subnet_group",
        "cfn_stack",
        "aws_application",
        "elastic_ip",
        # Stage 2: an Auto Scaling group, derived from its instances' aws:autoscaling:groupName
        # tag (graph.derive); no Auto Scaling call is made.
        "asg",
    }
)

# Stage 2 (ADR-023 section 4): what may belong to an application, ...
MEMBER_KINDS: frozenset[str] = frozenset(
    {
        "ec2_instance",
        "ebs_volume",
        "alb",
        "nlb",
        "target_group",
        "rds_instance",
        "rds_cluster",
        "elasticache",
        "lambda",
        "ecs_service",
        "eks_cluster",
        "eks_nodegroup",
        "apigw_rest",
        "apigw_http",
        "cloudfront",
        "s3_bucket",
        "dynamodb_table",
        "sqs_queue",
        "sns_topic",
        "elastic_ip",
        "asg",
        "other",
    }
)
# ... shared network infrastructure, never claimed by signals 1-4: it is shared, or belongs to
# the one application that uses it ...
INFRA_KINDS: frozenset[str] = frozenset(
    {
        "nat_gateway",
        "igw",
        "eigw",
        "vpce_gateway",
        "vpce_interface",
        "tgw_attachment",
        "vpc_peering",
        "route53_zone",
    }
)
# ... and evidence and containers, never members.
STRUCTURAL_KINDS: frozenset[str] = frozenset(
    {
        "vpc",
        "az",
        "subnet",
        "route_table",
        "security_group",
        "eni",
        "listener",
        "listener_rule",
        "event_source_mapping",
        "db_subnet_group",
        "cache_subnet_group",
        "cfn_stack",
        "aws_application",
    }
)

DENIED_CODES = frozenset(
    {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "UnauthorizedException"}
)
THROTTLED_CODES = frozenset(
    {"Throttling", "ThrottlingException", "RequestLimitExceeded", "TooManyRequestsException"}
)
# A Region the account has not enabled, or an API the Region does not offer.
NOT_AVAILABLE_CODES = frozenset(
    {
        "OptInRequired",
        "UnrecognizedClientException",
        "AuthFailure",
        "InvalidAction",
        "UnsupportedOperation",
    }
)

_RANK: dict[str, int] = {
    "ok": 0,
    "not_called": 1,
    "not_available": 2,
    "throttled": 3,
    "error": 4,
    "denied": 5,
}


@dataclass(frozen=True)
class MapNodeRecord:
    node_id: str
    kind: str
    native_id: str
    account_id: str
    region: str | None = None
    arn: str | None = None
    az: str | None = None
    vpc_id: str | None = None
    subnet_id: str | None = None
    name: str | None = None
    tags: dict[str, str] = field(default_factory=dict)
    cfn_stack: str | None = None
    attrs: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown node kind: {self.kind}")


@dataclass
class Collected:
    nodes: list[MapNodeRecord] = field(default_factory=list)
    # "ec2:DescribeVpcs" -> Coverage, one Region per Collected
    calls: dict[str, Coverage] = field(default_factory=dict)

    def record(self, action: str, coverage: Coverage) -> None:
        """Keep the worst verdict seen for an action (a call made once per parent can differ)."""
        previous = self.calls.get(action)
        if previous is None or _RANK[coverage] > _RANK[previous]:
            self.calls[action] = coverage

    def extend(self, other: Collected) -> None:
        self.nodes.extend(other.nodes)
        for action, coverage in other.calls.items():
            self.record(action, coverage)


def node_id(account_id: str, region: str | None, native_id: str) -> str:
    return f"{account_id}:{region or 'global'}:{native_id}"


def function_arn(arn: str) -> str:
    """A Lambda function ARN without its ``:alias`` or ``:version`` qualifier.

    ``arn:<partition>:lambda:<region>:<account>:function:<name>[:<qualifier>]``; any other ARN
    is returned as it is.
    """
    parts = arn.split(":")
    if len(parts) > 7 and parts[0] == "arn" and parts[2] == "lambda" and parts[5] == "function":
        return ":".join(parts[:7])
    return arn


def partition_for(region: str) -> str:
    """The ARN partition a Region belongs to (``arn:<partition>:...``)."""
    if region.startswith("cn-"):
        return "aws-cn"
    if region.startswith("us-gov-"):
        return "aws-us-gov"
    return "aws"


def keep(item: dict[str, Any], fields: Iterable[str]) -> dict[str, Any]:
    """Copy only the named fields, leaving out any that are absent or None."""
    return {f: item[f] for f in fields if item.get(f) is not None}


def coverage_for(code: str) -> Coverage:
    if code in DENIED_CODES:
        return "denied"
    if code in THROTTLED_CODES:
        return "throttled"
    if code in NOT_AVAILABLE_CODES:
        return "not_available"
    return "error"


def _failure(exc: Exception) -> tuple[Coverage, str]:
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", "ClientError"))
        return coverage_for(code), code
    return "error", type(exc).__name__


def _log_failure(action: str, coverage: Coverage, code: str) -> None:
    # Action, verdict and error code only: never a body, tag, ARN or address (S13).
    log.warning("costmap call %s: %s (%s)", action, coverage, code)


def paged(
    collected: Collected,
    action: str,
    fn: Callable[..., dict[str, Any]],
    key: str,
    token_in: str,
    token_out: str,
    **kw: Any,
) -> list[dict[str, Any]]:
    """Call ``fn`` until its ``token_out`` is empty, returning every item under ``key``.

    An empty ``token_in`` means the call is not paginated. Stops with ``error`` when the service
    repeats a token or after MAX_PAGES pages. Never raises ClientError or BotoCoreError: the
    verdict goes into ``collected.calls`` and whatever was read is returned.
    """
    items: list[dict[str, Any]] = []
    token: str | None = None
    seen: str | None = None
    pages = 0
    try:
        while True:
            args = dict(kw)
            if token:
                args[token_in] = token
            response = fn(**args)
            items.extend(response.get(key) or [])
            pages += 1
            token = response.get(token_out) if token_in else None
            if not token:
                break
            if token == seen or pages >= MAX_PAGES:
                collected.record(action, "error")
                _log_failure(action, "error", "PaginationLimit")
                return items
            seen = token
    except (ClientError, BotoCoreError) as exc:
        coverage, code = _failure(exc)
        collected.record(action, coverage)
        _log_failure(action, coverage, code)
        return items
    collected.record(action, "ok")
    return items


def single(
    collected: Collected, action: str, fn: Callable[..., dict[str, Any]], **kw: Any
) -> dict[str, Any] | None:
    """One unpaginated call returning a whole response (None when it failed)."""
    try:
        response = fn(**kw)
    except (ClientError, BotoCoreError) as exc:
        coverage, code = _failure(exc)
        collected.record(action, coverage)
        _log_failure(action, coverage, code)
        return None
    collected.record(action, "ok")
    return response


def skip_children(out: Collected, parents: Sequence[str], children: Sequence[str]) -> None:
    """Mark child calls that never ran because a parent call failed.

    A parent that succeeded with nothing to follow up on is a real "none" and adds nothing.
    """
    if any(out.calls.get(p, "ok") != "ok" for p in parents):
        for child in children:
            if child not in out.calls:
                out.record(child, "not_called")


def tags_of(
    pairs: Iterable[dict[str, Any]] | None, key: str = "Key", value: str = "Value"
) -> dict[str, str]:
    return {p[key]: p.get(value, "") for p in pairs or [] if key in p}
