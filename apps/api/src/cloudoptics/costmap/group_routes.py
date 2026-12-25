"""Application groups: list, review, confirm, edit, reject, restore, merge, create, settings.

ADR-023 sections 4 and 9 (cost map stage 2 Task 7). Every route goes through ``require_role``
(S20: reads for viewers and up, decisions for members and admins, settings for admins; a
connect-invite session never gets here). A group is found only in the path's workspace and in
an AWS connection of it with the map on (or lost): anything else is a 404 (S18), with row-level
security as the second layer.

Writes:

- take the connection's advisory lock first (``build.lock_connection``), then the snapshot row
  lock (``build.LOCK_SNAPSHOT``), then the group rows, so a build never interleaves with a
  decision, whichever snapshot each works on (S21);
- compare the client's ``version`` with the stored one (409 ``CHANGED`` when it moved);
- bump ``version``, store the decision and run ``build.regroup`` in the same transaction, so
  the answer is the new state;
- write ``baseline`` (the member node ids at decision time): confirm, edit and acknowledge
  after the regroup; reject before it, since a rejected group holds nothing afterwards;
- audit after the regroup (the audit chain takes an advisory lock), with ids, names and
  counts only.

Request bodies forbid unknown fields (S19): status, flags, signal and version are never set by
a client. Responses carry node ids, kinds, names and short ids, never ARNs or attributes.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import datetime
from functools import lru_cache
from typing import Annotated, Any, Literal
from zoneinfo import available_timezones

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import (
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.costmap import build, costs, couldnt_see, deploy_jobs
from cloudoptics.costmap.deploy_couldnt_see import DeployFacts
from cloudoptics.costmap.graph import GRAPH_VERSION
from cloudoptics.costmap.grouping import DEFAULT_SETTINGS
from cloudoptics.costmap.jobs import regroup_after_commit, report_after_commit
from cloudoptics.costmap.model import INFRA_KINDS, MEMBER_KINDS
from cloudoptics.costmap.routes import CouldntSee
from cloudoptics.costmap.rules import MAX_NODES, GroupRules, NodeId, TagKeyText, merge
from cloudoptics.identity.deps import AdminAccess, MemberAccess, Session, TenantAccess, ViewerAccess
from cloudoptics.platform.api import ApiModel, user_actor
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings

router = APIRouter(prefix="/v1/tenants/{tenant_id}", tags=["map"])

MAX_MEMBERS = 2000  # S23
MAX_GROUPS = 1000  # per connection
MAX_EDGES = 5000
MAX_ADDABLE = 500
MAX_MERGE = 5
#: Kinds a person may add to a group, and that count as "not in an application" when unclaimed.
ADDABLE_KINDS = sorted(MEMBER_KINDS | INFRA_KINDS)

CHANGED = "This group changed. Reload to see the latest."
PENDING = "We are still grouping your resources. Try again in a minute."
BUILD_FAILED = "We could not group this account's latest map. We try again every hour."
SHARED_FIXED = "Shared groups are kept by Cloudoptics, so they cannot be changed."
NOT_SUGGESTED = "Only a suggested group can be confirmed or rejected."
NOT_CONFIRMED = "Only a confirmed application has changes to mark as seen."
RESTORE_FIRST = "This group was rejected. Restore it first."
NOTHING_TO_RESTORE = "This group is already a suggestion."
NOT_IN_MAP = "Some of these resources are not in the latest map. Reload and choose again."
MERGE_STATUS = "Only suggested and confirmed groups can be merged."
MERGE_SELF = "Choose other groups to merge with this one."
MERGE_TOO_WIDE = "These groups have too many rules to merge. Merge fewer at a time."
UNREADABLE = "This group's rules could not be read, so it cannot be changed here. Contact support."
TOO_MANY = f"A group can have at most {MAX_NODES} resources added or taken out by hand."

MAPPED = text(
    "SELECT id FROM cloud_connection WHERE tenant_id = :t AND provider = 'aws' "
    "AND status <> 'disconnected' AND map_access IN ('on', 'lost') ORDER BY created_at, id"
)
# The newest good snapshot of each connection (what the build works on) ...
NEWEST = text(
    "SELECT DISTINCT ON (connection_id) connection_id, id, graph_version, built_at, build_error "
    "FROM map_snapshot WHERE tenant_id = :t AND connection_id = ANY(:c) "
    "AND status IN ('succeeded', 'partial') ORDER BY connection_id, started_at DESC, id DESC"
)
# ... and the newest good one that has been built (what the screens read until it is).
NEWEST_BUILT = text(
    "SELECT DISTINCT ON (connection_id) connection_id, id FROM map_snapshot "
    "WHERE tenant_id = :t AND connection_id = ANY(:c) AND status IN ('succeeded', 'partial') "
    "AND graph_version IS NOT NULL ORDER BY connection_id, started_at DESC, id DESC"
)
# The same columns in both (semgrep: no f-strings in text()).
LIST_GROUPS = text(
    "SELECT g.id, g.connection_id, g.name, g.suggested_name, g.signal, g.status, g.shared, "
    "g.edited, g.rules, g.confirmed_at, g.confirmed_without_edit, g.merged_into, g.baseline, "
    "g.last_seen_snapshot_id, g.version, a.live, a.downtime, a.sensitivity, a.busiest, "
    "a.busiest_tz, a.replaceable, a.first_request_delay, a.answered_at, "
    "a.group_id IS NOT NULL AS has_answers "
    "FROM map_group g LEFT JOIN map_group_answer a ON a.group_id = g.id "
    "WHERE g.tenant_id = :t AND g.connection_id = ANY(:c) ORDER BY g.connection_id, g.id"
)
ONE_GROUP = text(
    "SELECT g.id, g.connection_id, g.name, g.suggested_name, g.signal, g.status, g.shared, "
    "g.edited, g.rules, g.confirmed_at, g.confirmed_without_edit, g.merged_into, g.baseline, "
    "g.last_seen_snapshot_id, g.version, a.live, a.downtime, a.sensitivity, a.busiest, "
    "a.busiest_tz, a.replaceable, a.first_request_delay, a.answered_at, "
    "a.group_id IS NOT NULL AS has_answers "
    "FROM map_group g JOIN cloud_connection c "
    "ON c.tenant_id = g.tenant_id AND c.id = g.connection_id "
    "LEFT JOIN map_group_answer a ON a.group_id = g.id "
    "WHERE g.tenant_id = :t AND g.id = :g AND c.provider = 'aws' AND c.status <> 'disconnected' "
    "AND c.map_access IN ('on', 'lost')"
)
SNAPSHOT_COVERAGE = text("SELECT coverage FROM map_snapshot WHERE id = :s")
LOCK_GROUP = text("SELECT id FROM map_group WHERE id = :g AND tenant_id = :t FOR UPDATE")
MEMBER_IDS = text(
    "SELECT snapshot_id, group_id, node_id FROM map_membership WHERE tenant_id = :t "
    "AND snapshot_id = ANY(:s) AND role = 'member'"
)
GROUP_MEMBER_IDS = text(
    "SELECT node_id FROM map_membership WHERE snapshot_id = :s AND group_id = :g "
    "AND role = 'member' ORDER BY node_id"
)
LEFTOVERS = text(
    "SELECT n.snapshot_id, n.account_id, n.region, count(*) AS n FROM map_node n "
    "WHERE n.tenant_id = :t AND n.snapshot_id = ANY(:s) AND n.kind = ANY(:k) AND NOT EXISTS ("
    "SELECT 1 FROM map_membership m WHERE m.snapshot_id = n.snapshot_id "
    "AND m.node_id = n.node_id AND m.role = 'member') "
    "GROUP BY n.snapshot_id, n.account_id, n.region ORDER BY n.account_id, n.region"
)
ADDABLE = text(
    "SELECT n.node_id, n.kind, n.name, n.native_id, n.region FROM map_node n "
    "WHERE n.snapshot_id = :s AND n.kind = ANY(:k) AND NOT EXISTS ("
    "SELECT 1 FROM map_membership m WHERE m.snapshot_id = n.snapshot_id "
    "AND m.node_id = n.node_id AND m.role = 'member') ORDER BY n.kind, n.node_id LIMIT :limit"
)
MEMBERS = text(
    "SELECT m.node_id, m.role, m.reason, m.also_matches, m.confidence, n.kind, n.name, "
    "n.native_id, n.region, n.az, s.subnet_type, s.node_id IS NOT NULL AS in_subnet "
    "FROM map_membership m JOIN map_node n ON n.snapshot_id = m.snapshot_id "
    "AND n.node_id = m.node_id LEFT JOIN map_node s ON s.snapshot_id = n.snapshot_id "
    "AND s.kind = 'subnet' AND s.native_id = n.subnet_id AND s.account_id = n.account_id "
    "AND s.region IS NOT DISTINCT FROM n.region "
    "WHERE m.snapshot_id = :s AND m.group_id = :g "
    "ORDER BY (m.role <> 'member'), n.kind, m.node_id LIMIT :limit"
)
EDGES = text(
    "SELECT src, dst, kind, provenance, confidence, evidence FROM map_edge "
    "WHERE snapshot_id = :s AND src = ANY(:ids) AND dst = ANY(:ids) "
    "ORDER BY src, dst, kind LIMIT :limit"
)
GROUP_NAMES = text("SELECT id, name FROM map_group WHERE tenant_id = :t AND id = ANY(:ids)")
TAG_GROUPS = text(
    "SELECT id, name, rules FROM map_group WHERE tenant_id = :t AND connection_id = :c "
    "AND signal = 'tag' AND status <> 'rejected' AND id <> :g ORDER BY name, id"
)
SEED_NODE = text(
    "SELECT kind, name, native_id FROM map_node WHERE snapshot_id = :s AND node_id = :n"
)
APP_NODE = text(
    "SELECT name FROM map_node WHERE snapshot_id = :s AND kind = 'aws_application' "
    "AND arn = :arn ORDER BY node_id LIMIT 1"
)
NODES_IN = text(
    "SELECT node_id FROM map_node WHERE snapshot_id = :s AND node_id = ANY(:ids) AND kind = ANY(:k)"
)
CONNECTION = text(
    "SELECT id FROM cloud_connection WHERE tenant_id = :t AND id = :c AND provider = 'aws' "
    "AND status <> 'disconnected' AND map_access IN ('on', 'lost')"
)
CONFIRM = text(
    "UPDATE map_group SET status = 'confirmed', confirmed_by = :u, confirmed_at = now(), "
    "confirmed_without_edit = CASE WHEN signal IN ('manual', 'shared') THEN NULL "
    "ELSE NOT edited END, version = version + 1, updated_at = now() WHERE id = :g"
)
REJECT = text(
    "UPDATE map_group SET status = 'rejected', rejected_by = :u, rejected_at = now(), "
    "merged_into = :into, baseline = CAST(:baseline AS text[]), confirmed_by = NULL, "
    "confirmed_at = NULL, confirmed_without_edit = NULL, version = version + 1, "
    "updated_at = now() WHERE id = :g"
)
RESTORE = text(
    "UPDATE map_group SET status = 'suggested', rejected_by = NULL, rejected_at = NULL, "
    "merged_into = NULL, confirmed_by = NULL, confirmed_at = NULL, "
    "confirmed_without_edit = NULL, version = version + 1, updated_at = now() WHERE id = :g"
)
EDIT = text(
    "UPDATE map_group SET name = :name, rules = CAST(:rules AS jsonb), "
    "edited = edited OR :changed, version = version + 1, updated_at = now() WHERE id = :g"
)
# A merge is an edit (F2), also into a group confirmed before it.
MERGED_INTO_CONFIRMED = text(
    "UPDATE map_group SET confirmed_without_edit = false WHERE id = :g AND status = 'confirmed' "
    "AND confirmed_without_edit IS NOT NULL"
)
SET_BASELINE = text("UPDATE map_group SET baseline = CAST(:baseline AS text[]) WHERE id = :g")
CREATE = text(
    "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, status, "
    "edited, confirmed_by, confirmed_at, baseline) VALUES (:id, :t, :c, :seed, :name, 'manual', "
    "CAST(:rules AS jsonb), 'confirmed', true, :u, now(), CAST(:baseline AS text[]))"
)
# Questions 5 and 6 (Task 22): ``:set_r`` / ``:set_f`` false keeps the stored value (the key
# was left out of the body); true writes the given value, null included.
UPSERT_ANSWERS = text(
    "INSERT INTO map_group_answer (group_id, tenant_id, live, downtime, sensitivity, busiest, "
    "busiest_tz, replaceable, first_request_delay, answered_by, answered_at) VALUES (:g, :t, "
    ":live, :downtime, :sensitivity, :busiest, :tz, :replaceable, :first_request_delay, :u, "
    "now()) ON CONFLICT (group_id) DO UPDATE SET live = EXCLUDED.live, "
    "downtime = EXCLUDED.downtime, sensitivity = EXCLUDED.sensitivity, "
    "busiest = EXCLUDED.busiest, busiest_tz = EXCLUDED.busiest_tz, "
    "replaceable = CASE WHEN CAST(:set_r AS boolean) THEN EXCLUDED.replaceable "
    "ELSE map_group_answer.replaceable END, "
    "first_request_delay = CASE WHEN CAST(:set_f AS boolean) THEN EXCLUDED.first_request_delay "
    "ELSE map_group_answer.first_request_delay END, "
    "answered_by = EXCLUDED.answered_by, answered_at = now() "
    "RETURNING live, downtime, sensitivity, busiest, busiest_tz, replaceable, "
    "first_request_delay, answered_at, true AS has_answers"
)
SELECT_SETTINGS = text("SELECT app_tag_keys, env_tag_keys FROM map_setting WHERE tenant_id = :t")
UPSERT_SETTINGS = text(
    "INSERT INTO map_setting (tenant_id, app_tag_keys, env_tag_keys, updated_by, updated_at) "
    "VALUES (:t, CAST(:a AS text[]), CAST(:e AS text[]), :u, now()) ON CONFLICT (tenant_id) "
    "DO UPDATE SET app_tag_keys = EXCLUDED.app_tag_keys, env_tag_keys = EXCLUDED.env_tag_keys, "
    "updated_by = EXCLUDED.updated_by, updated_at = now()"
)

Status = Literal["suggested", "confirmed", "rejected"]
Signal = Literal["awsApplication", "stack", "tag", "component", "manual", "shared"]
GroupName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


# --- bodies (S19: unknown fields are refused) ---------------------------------------------


class _Body(ApiModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class VersionBody(_Body):
    version: int


class GroupEdit(_Body):
    """``include``: node ids to add (taken off the exclude list); ``exclude``: node ids to take
    out (taken off the include list). ``acknowledge`` marks "new since you confirmed" as seen."""

    version: int
    name: GroupName | None = None
    include: list[NodeId] | None = Field(None, max_length=MAX_NODES)
    exclude: list[NodeId] | None = Field(None, max_length=MAX_NODES)
    acknowledge: bool = False

    @model_validator(mode="after")
    def _something(self) -> GroupEdit:
        if self.name is None and not self.include and not self.exclude and not self.acknowledge:
            raise ValueError("Nothing to change")
        return self


class MergeRef(_Body):
    id: uuid.UUID
    version: int


class MergeBody(_Body):
    version: int
    others: list[MergeRef] = Field(min_length=1, max_length=MAX_MERGE)


class CreateBody(_Body):
    connection_id: uuid.UUID
    name: GroupName
    node_ids: list[NodeId] = Field(min_length=1, max_length=MAX_NODES)


class MapSettings(_Body):
    app_tag_keys: list[TagKeyText] = Field(min_length=1, max_length=10)
    env_tag_keys: list[TagKeyText] = Field(max_length=10)

    @field_validator("app_tag_keys", "env_tag_keys")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Each tag key once")
        return value


class SettingsSaved(ApiModel):
    """The saved settings, and how many connections are being regrouped with them."""

    app_tag_keys: list[str]
    env_tag_keys: list[str]
    regrouping: int


# --- answers ------------------------------------------------------------------------------

Live = Literal["live", "pre_launch", "internal", "not_used"]
Downtime = Literal["minutes", "hours", "day", "longer"]
Sensitivity = Literal["public", "internal", "personal", "payment_or_health"]
Busiest = Literal["business_hours", "evenings", "around_the_clock", "unknown"]
#: Questions 5 and 6 (ADR-024 §6.4, A3).
YesNo = Literal["yes", "no", "dont_know"]
NO_TZ = "Choose the time zone of your business hours."
NOT_ANSWERABLE = "Only a confirmed application has the four questions. Confirm it first."
ANSWERS_CHANGED = "These answers changed. Reload to see the latest."


@lru_cache(maxsize=1)
def _zones() -> frozenset[str]:
    return frozenset(available_timezones())


class AnswersBody(_Body):
    """A missing or null field means "not answered yet". ``busiest_tz`` is needed for, and kept
    only with, business hours. ``answered_at`` is required: the value the client loaded (null
    before the first answers), refused with a 409 when someone saved since (S21)."""

    answered_at: datetime | None

    live: Live | None = None
    downtime: Downtime | None = None
    sensitivity: Sensitivity | None = None
    busiest: Busiest | None = None
    busiest_tz: Annotated[str, StringConstraints(max_length=64)] | None = None
    #: Questions 5 and 6, for a workspace with deployment advice (ignored otherwise). A key left
    #: out keeps the stored answer; an explicit null clears it (PR 10a review I1, I2).
    replaceable: YesNo | None = None
    first_request_delay: YesNo | None = None

    @model_validator(mode="after")
    def _time_zone(self) -> AnswersBody:
        if self.busiest == "business_hours":
            if not self.busiest_tz or self.busiest_tz not in _zones():
                raise ValueError(NO_TZ)
        else:
            self.busiest_tz = None
        return self


class Answers(ApiModel):
    live: Live | None
    downtime: Downtime | None
    sensitivity: Sensitivity | None
    busiest: Busiest | None
    busiest_tz: str | None
    complete: bool
    answered_at: datetime | None


class AnswersDeploy(Answers):
    """The answers with questions 5 and 6, sent only to a workspace with deployment advice (the
    web asks them only when both keys are present). ``complete`` stays the four questions'."""

    replaceable: YesNo | None
    first_request_delay: YesNo | None


def answers_of(row: Any, *, deploy: bool = False) -> Answers | None:
    """The stored answers. With ``deploy`` (deployment advice on for the workspace) questions 5
    and 6 are included, and a confirmed, non-shared application with no answers yet gets all six
    as null rather than none (decided 21 Dec 2026), so questions 5 and 6 are offered from the
    start."""
    if not row.has_answers:
        if deploy and row.status == "confirmed" and not row.shared:
            return AnswersDeploy(
                live=None,
                downtime=None,
                sensitivity=None,
                busiest=None,
                busiest_tz=None,
                replaceable=None,
                first_request_delay=None,
                complete=False,
                answered_at=None,
            )
        return None
    given = (row.live, row.downtime, row.sensitivity, row.busiest)
    four: dict[str, Any] = {
        "live": row.live,
        "downtime": row.downtime,
        "sensitivity": row.sensitivity,
        "busiest": row.busiest,
        "busiest_tz": row.busiest_tz,
        "complete": all(v is not None for v in given),
        "answered_at": row.answered_at,
    }
    if deploy:
        return AnswersDeploy(
            **four, replaceable=row.replaceable, first_request_delay=row.first_request_delay
        )
    return Answers(**four)


# --- responses ----------------------------------------------------------------------------


class BuildState(ApiModel):
    """ready: built with the current rules. pending: grouping now. stale: built with older rules,
    or the last build failed (the hourly re-check retries). none: no discovery has finished."""

    state: Literal["ready", "pending", "stale", "none"]
    built_at: datetime | None


class GroupSummary(ApiModel):
    id: uuid.UUID
    connection_id: uuid.UUID
    name: str
    suggested_name: str | None
    signal: Signal
    status: Status
    shared: bool
    edited: bool
    member_count: int
    new_since_confirmed: int
    gone_since_confirmed: int
    answered: bool
    version: int
    current: bool
    merged_into: uuid.UUID | None


class Leftover(ApiModel):
    account_id: str
    region: str | None
    count: int


class ConnectionGroups(ApiModel):
    connection_id: uuid.UUID
    snapshot_id: uuid.UUID | None
    build: BuildState
    groups: list[GroupSummary]
    groups_truncated: bool
    not_in_application: list[Leftover]


class GroupRef(ApiModel):
    id: uuid.UUID
    name: str


class Member(ApiModel):
    node_id: str
    kind: str
    name: str | None
    short_id: str
    region: str | None
    az: str | None
    # unknown: in a subnet whose route tables we could not read ("couldn't check").
    subnet_type: Literal["public", "private", "isolated", "unknown"] | None
    role: Literal["member", "shared_use"]
    reason: str
    # A shared use found by inference: medium, or low (only a security group admitting itself:
    # shown as "possible", and left out of any cost split). None for configuration.
    confidence: Literal["high", "medium", "low"] | None
    new_since_confirmed: bool
    also_matches: list[GroupRef]


class MapEdgeOut(ApiModel):
    src: str
    dst: str
    kind: str
    provenance: Literal["config", "derived", "inferred", "customer", "bill"]
    confidence: Literal["high", "medium", "low"] | None
    evidence: str


class Linked(ApiModel):
    id: uuid.UUID
    name: str
    env: str | None


class Addable(ApiModel):
    node_id: str
    kind: str
    name: str | None
    short_id: str
    region: str | None


class GroupDetail(GroupSummary):
    source: str | None  # what the suggestion came from: a stack, a tag, an application, a seed
    confirmed_at: datetime | None
    confirmed_without_edit: bool | None
    include: list[str]
    exclude: list[str]
    members: list[Member]
    truncated: bool
    edges: list[MapEdgeOut]
    linked: list[Linked]
    answers: AnswersDeploy | Answers | None
    couldnt_see: list[CouldntSee]
    addable: list[Addable]
    addable_truncated: bool


# --- helpers ------------------------------------------------------------------------------


def short_id(native_id: str) -> str:
    """The last part of an id or ARN: never the ARN itself (no account id)."""
    return native_id.rsplit("/", 1)[-1].rsplit(":", 1)[-1]


def _rules(row: Any) -> GroupRules | None:
    try:
        return GroupRules.model_validate(row.rules)
    except ValidationError:
        return None


def _build_state(newest: Any) -> BuildState:
    if newest is None:
        return BuildState(state="none", built_at=None)
    if newest.graph_version == GRAPH_VERSION:
        return BuildState(state="ready", built_at=newest.built_at)
    if newest.graph_version is None and newest.build_error is None:
        return BuildState(state="pending", built_at=None)
    return BuildState(state="stale", built_at=newest.built_at)


def _visible(row: Any, members: set[str], include_rejected: bool) -> bool:
    if row.status == "rejected":
        return include_rejected
    # A suggestion the newest map no longer produces is hidden unless the customer edited it.
    return not (row.status == "suggested" and not row.edited and not members)


def _summary(row: Any, snapshot_id: uuid.UUID | None, members: set[str]) -> dict[str, Any]:
    confirmed = row.status == "confirmed" and not row.shared
    baseline = set(row.baseline or ())
    answers = answers_of(row)
    return {
        "id": row.id,
        "connection_id": row.connection_id,
        "name": row.name,
        "suggested_name": row.suggested_name,
        "signal": row.signal,
        "status": row.status,
        "shared": row.shared,
        "edited": row.edited,
        "member_count": len(members),
        "new_since_confirmed": len(members - baseline) if confirmed else 0,
        "gone_since_confirmed": len(baseline - members) if confirmed else 0,
        "answered": answers is not None and answers.complete,
        "version": row.version,
        # In the newest map: it holds resources there. (``last_seen_snapshot_id`` alone is not
        # enough: a regroup of the same snapshot can leave a group with nothing.)
        "current": bool(members),
        "merged_into": row.merged_into,
    }


async def _base_snapshot(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> uuid.UUID | None:
    found = (await session.execute(NEWEST_BUILT, {"t": tenant_id, "c": [connection_id]})).first()
    return found.id if found is not None else None


async def _group(session: AsyncSession, tenant_id: uuid.UUID, group_id: uuid.UUID) -> Any:
    row = (await session.execute(ONE_GROUP, {"t": tenant_id, "g": group_id})).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Group not found")
    return row


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, detail)


async def _source(session: AsyncSession, row: Any, snapshot_id: uuid.UUID | None) -> str | None:
    rules = _rules(row)
    if rules is None:
        return None
    m = rules.match
    if m.stack is not None:
        return m.stack.root_stack_name
    if m.tag is not None:
        env = f", {m.tag.env_key}={m.tag.env}" if m.tag.env_key else ""
        return f"{m.tag.app_key}={m.tag.app}{env}"
    if m.aws_application:
        if snapshot_id is not None:
            name = (
                await session.execute(APP_NODE, {"s": snapshot_id, "arn": m.aws_application})
            ).scalar()
            if name:
                return str(name)
        return short_id(m.aws_application)
    if m.component_seed and snapshot_id is not None:
        seed = (await session.execute(SEED_NODE, {"s": snapshot_id, "n": m.component_seed})).first()
        if seed is not None:
            return str(seed.name or short_id(seed.native_id))
    return None


async def _linked(session: AsyncSession, tenant_id: uuid.UUID, row: Any) -> list[Linked]:
    rules = _rules(row)
    if row.signal != "tag" or rules is None or rules.match.tag is None:
        return []
    mine = rules.match.tag
    found = []
    params = {"t": tenant_id, "c": row.connection_id, "g": row.id}
    for other in (await session.execute(TAG_GROUPS, params)).all():
        theirs = _rules(other)
        tag = theirs.match.tag if theirs is not None else None
        same_app = tag is not None and (tag.app_key, tag.app) == (mine.app_key, mine.app)
        if same_app and tag is not None and (tag.env_key, tag.env) != (mine.env_key, mine.env):
            found.append(Linked(id=other.id, name=other.name, env=tag.env))
    return found


async def _detail(session: AsyncSession, tenant_id: uuid.UUID, group_id: uuid.UUID) -> GroupDetail:
    row = await _group(session, tenant_id, group_id)
    snapshot_id = await _base_snapshot(session, tenant_id, row.connection_id)
    members: list[Any] = []
    held: set[str] = set()
    if snapshot_id is not None:
        params = {"s": snapshot_id, "g": row.id, "limit": MAX_MEMBERS + 1}
        members = list((await session.execute(MEMBERS, params)).all())
        held = {
            r.node_id
            for r in (
                await session.execute(GROUP_MEMBER_IDS, {"s": snapshot_id, "g": row.id})
            ).all()
        }
    truncated = len(members) > MAX_MEMBERS
    members = members[:MAX_MEMBERS]
    other_ids = sorted({g for m in members for g in (m.also_matches or ())}, key=str)
    names: dict[uuid.UUID, str] = {}
    if other_ids:
        found = await session.execute(GROUP_NAMES, {"t": tenant_id, "ids": other_ids})
        names = {r.id: r.name for r in found.all()}
    confirmed = row.status == "confirmed" and not row.shared
    baseline = set(row.baseline or ())
    out_members = [
        Member(
            node_id=m.node_id,
            kind=m.kind,
            name=m.name,
            short_id=short_id(m.native_id),
            region=m.region,
            az=m.az,
            subnet_type=(m.subnet_type or "unknown") if m.in_subnet else None,
            role=m.role,
            reason=m.reason,
            confidence=m.confidence,
            new_since_confirmed=confirmed and m.role == "member" and m.node_id not in baseline,
            also_matches=[
                GroupRef(id=g, name=names[g]) for g in (m.also_matches or ()) if g in names
            ],
        )
        for m in members
    ]
    edges: list[MapEdgeOut] = []
    addable: list[Addable] = []
    if snapshot_id is not None:
        ids = [m.node_id for m in out_members]
        if ids:
            params = {"s": snapshot_id, "ids": ids, "limit": MAX_EDGES}
            edges = [MapEdgeOut.model_validate(e) for e in (await session.execute(EDGES, params))]
        if not row.shared:
            params = {"s": snapshot_id, "k": ADDABLE_KINDS, "limit": MAX_ADDABLE + 1}
            addable = [
                Addable(
                    node_id=n.node_id,
                    kind=n.kind,
                    name=n.name,
                    short_id=short_id(n.native_id),
                    region=n.region,
                )
                for n in (await session.execute(ADDABLE, params)).all()
            ]
    lines = await application_lines(
        session,
        tenant_id,
        snapshot_id,
        row.connection_id,
        row.id,
        kinds={m.kind for m in out_members},
        subnets_unknown=any(m.subnet_type == "unknown" for m in out_members),
        possible_uses=sum(1 for m in out_members if m.confidence == "low"),
        deploy=await deploy_facts_for(session, tenant_id, row.id, row.connection_id, snapshot_id),
    )
    rules = _rules(row)
    return GroupDetail(
        **_summary(row, snapshot_id, held),
        source=await _source(session, row, snapshot_id),
        confirmed_at=row.confirmed_at,
        confirmed_without_edit=row.confirmed_without_edit,
        include=list(rules.include) if rules else [],
        exclude=list(rules.exclude) if rules else [],
        members=out_members,
        truncated=truncated,
        edges=edges,
        linked=await _linked(session, tenant_id, row),
        answers=answers_of(row, deploy=get_settings().deploy_enabled(tenant_id)),
        couldnt_see=lines,
        addable=addable[:MAX_ADDABLE],
        addable_truncated=len(addable) > MAX_ADDABLE,
    )


async def application_lines(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    snapshot_id: uuid.UUID | None,
    connection_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    kinds: set[str],
    subnets_unknown: bool,
    possible_uses: int,
    deploy: DeployFacts | None = None,
) -> list[CouldntSee]:
    """The review screen's "What we couldn't see": the drawn snapshot's coverage, and the
    connection's costed snapshot's cost facts (the same snapshot the cost panel reads), then the
    deployment advice lines when ``deploy`` is given."""
    coverage: Any = None
    if snapshot_id is not None:
        coverage = (await session.execute(SNAPSHOT_COVERAGE, {"s": snapshot_id})).scalar()
    costed = await costs.newest_costed_snapshot(session, connection_id)
    return couldnt_see.for_application(
        coverage if isinstance(coverage, dict) else {},
        kinds=kinds,
        subnets_unknown=subnets_unknown,
        possible_uses=possible_uses,
        not_drawn=0,
        costs=await couldnt_see.cost_facts(
            session, costed, connection_id, group_id, tenant_id=tenant_id
        ),
        deploy=deploy,
    )


async def deploy_facts_for(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    group_id: uuid.UUID,
    connection_id: uuid.UUID,
    snapshot_id: uuid.UUID | None,
) -> DeployFacts | None:
    """The application's deployment advice facts (ADR-024 section 11) when deployment advice is
    on for the workspace; None otherwise, which leaves "What we couldn't see" as it was."""
    if not get_settings().deploy_enabled(tenant_id):
        return None
    return await deploy_jobs.deploy_facts(session, group_id, connection_id, snapshot_id=snapshot_id)


async def _lock(session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> uuid.UUID:
    """Lock the connection (S21), then the snapshot a decision regroups, and return it. That is
    the newest good snapshot; 409 while it is being built (a regroup needs its edges). When its
    build failed, the newest built one (what the screens show): the hourly re-check rebuilds the
    failed one with the decision in place. Read under the connection lock, so a build that
    finished meanwhile is seen."""
    await build.lock_connection(session, connection_id)
    target, state = await build.regroup_target(session, connection_id)
    if state == "failed":
        raise _conflict(BUILD_FAILED)
    if target is None:
        raise _conflict(PENDING)
    await session.execute(build.LOCK_SNAPSHOT, {"s": target})
    return uuid.UUID(str(target))


async def _locked_group(
    session: AsyncSession, access: TenantAccess, group_id: uuid.UUID, version: int
) -> tuple[Any, uuid.UUID]:
    """The group, read again under the snapshot lock and its own row lock, at ``version``."""
    row = await _group(session, access.tenant_id, group_id)
    snapshot_id = await _lock(session, access.tenant_id, row.connection_id)
    await session.execute(LOCK_GROUP, {"g": group_id, "t": access.tenant_id})
    row = await _group(session, access.tenant_id, group_id)
    if row.version != version:
        raise _conflict(CHANGED)
    if row.shared:
        raise _conflict(SHARED_FIXED)
    return row, snapshot_id


async def _member_ids(session: AsyncSession, snapshot_id: uuid.UUID, group_id: Any) -> list[str]:
    params = {"s": snapshot_id, "g": group_id}
    return [r.node_id for r in (await session.execute(GROUP_MEMBER_IDS, params)).all()]


async def _in_map(session: AsyncSession, snapshot_id: uuid.UUID, ids: Sequence[str]) -> set[str]:
    """Which of ``ids`` are resources a person may add in this snapshot (this connection's)."""
    wanted = sorted(set(ids))
    if not wanted:
        return set()
    params = {"s": snapshot_id, "ids": wanted, "k": ADDABLE_KINDS}
    return {r.node_id for r in (await session.execute(NODES_IN, params)).all()}


async def _check_nodes(session: AsyncSession, snapshot_id: uuid.UUID, ids: Sequence[str]) -> None:
    if await _in_map(session, snapshot_id, ids) != set(ids):
        raise _conflict(NOT_IN_MAP)


async def _audit(
    session: AsyncSession,
    request: Request,
    access: TenantAccess,
    action: str,
    group_id: Any,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action=action,
        target_type="map_group",
        target_id=str(group_id),
        before=before,
        after=after,
    )


# --- routes -------------------------------------------------------------------------------


@router.get("/map/applications", response_model=list[ConnectionGroups])
async def list_applications(
    access: ViewerAccess, session: Session, include: Literal["rejected"] | None = None
) -> list[ConnectionGroups]:
    """Per AWS connection with the map on (or lost): its groups, what is not in an application,
    and how far grouping is."""
    t = access.tenant_id
    connections = [r.id for r in (await session.execute(MAPPED, {"t": t})).all()]
    newest = {
        r.connection_id: r for r in (await session.execute(NEWEST, {"t": t, "c": connections}))
    }
    base = {
        r.connection_id: r.id
        for r in (await session.execute(NEWEST_BUILT, {"t": t, "c": connections})).all()
    }
    snapshots = list(base.values())
    held: dict[tuple[uuid.UUID, uuid.UUID], set[str]] = {}
    for r in (await session.execute(MEMBER_IDS, {"t": t, "s": snapshots})).all():
        held.setdefault((r.snapshot_id, r.group_id), set()).add(r.node_id)
    left: dict[uuid.UUID, list[Leftover]] = {}
    params = {"t": t, "s": snapshots, "k": ADDABLE_KINDS}
    for r in (await session.execute(LEFTOVERS, params)).all():
        left.setdefault(r.snapshot_id, []).append(
            Leftover(account_id=str(r.account_id).strip(), region=r.region, count=r.n)
        )
    by_connection: dict[uuid.UUID, list[GroupSummary]] = {c: [] for c in connections}
    for row in (await session.execute(LIST_GROUPS, {"t": t, "c": connections})).all():
        snap = base.get(row.connection_id)
        members = held.get((snap, row.id), set()) if snap is not None else set()
        if snap is None or not _visible(row, members, include == "rejected"):
            continue
        by_connection[row.connection_id].append(
            GroupSummary.model_validate(_summary(row, snap, members))
        )
    out = []
    for c in connections:
        snap = base.get(c)
        groups = by_connection[c]
        out.append(
            ConnectionGroups(
                connection_id=c,
                snapshot_id=snap,
                build=_build_state(newest.get(c)),
                groups=groups[:MAX_GROUPS],
                groups_truncated=len(groups) > MAX_GROUPS,
                not_in_application=left.get(snap, []) if snap is not None else [],
            )
        )
    return out


@router.get("/map/applications/{group_id}", response_model=GroupDetail)
async def application(group_id: uuid.UUID, access: ViewerAccess, session: Session) -> GroupDetail:
    return await _detail(session, access.tenant_id, group_id)


@router.post("/map/applications", response_model=GroupDetail, status_code=status.HTTP_201_CREATED)
async def create_application(
    body: CreateBody, request: Request, access: MemberAccess, session: Session
) -> GroupDetail:
    """A group the customer makes by hand: confirmed at once, never "without edit"."""
    t = access.tenant_id
    found = (await session.execute(CONNECTION, {"t": t, "c": body.connection_id})).first()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Connection not found")
    snapshot_id = await _lock(session, t, body.connection_id)
    await _check_nodes(session, snapshot_id, body.node_ids)
    gid = uuid7()
    rules = GroupRules.model_validate({"match": {}, "include": sorted(set(body.node_ids))})
    await session.execute(
        CREATE,
        {
            "id": gid,
            "t": t,
            "c": body.connection_id,
            "seed": f"manual:{gid}",
            "name": body.name,
            "rules": json.dumps(rules.dump(), sort_keys=True),
            "u": access.user.id,
            "baseline": [],
        },
    )
    await build.regroup(session, t, snapshot_id)
    held = await _member_ids(session, snapshot_id, gid)
    await session.execute(SET_BASELINE, {"g": gid, "baseline": held})
    await _audit(
        session, request, access, "map.group_created", gid,
        after={"name": body.name, "connectionId": str(body.connection_id), "members": len(held)},
    )  # fmt: skip
    return await _detail(session, t, gid)


@router.patch("/map/applications/{group_id}", response_model=GroupDetail)
async def edit_application(
    group_id: uuid.UUID, body: GroupEdit, request: Request, access: MemberAccess, session: Session
) -> GroupDetail:
    """Rename, add or take out resources, or mark "new since you confirmed" as seen. While the
    group is a suggestion, any change marks it edited; marking as seen is never an edit."""
    row, snapshot_id = await _locked_group(session, access, group_id, body.version)
    if row.status == "rejected":
        raise _conflict(RESTORE_FIRST)
    if body.acknowledge and row.status != "confirmed":
        raise _conflict(NOT_CONFIRMED)
    rules = _rules(row)
    if rules is None:  # never replaced by an empty match: the criterion would be lost
        raise _conflict(UNREADABLE)
    include, exclude = set(rules.include), set(rules.exclude)
    added, removed = set(body.include or ()), set(body.exclude or ())
    present = await _in_map(session, snapshot_id, sorted(added | removed))
    # An id no longer in the map (or never in this connection's) may only come off a list.
    if (added | removed) - present - include - exclude:
        raise _conflict(NOT_IN_MAP)
    include = (include | (added & present)) - removed
    exclude = (exclude | (removed & present)) - added
    try:
        new_rules = GroupRules.model_validate(
            rules.dump() | {"include": sorted(include), "exclude": sorted(exclude)}
        )
    except ValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, TOO_MANY) from exc
    name = body.name if body.name is not None else row.name
    changed = name != row.name or new_rules != rules
    await session.execute(
        EDIT,
        {
            "g": row.id,
            "name": name,
            "rules": json.dumps(new_rules.dump(), sort_keys=True),
            "changed": changed,
        },
    )
    await build.regroup(session, access.tenant_id, snapshot_id)
    held = await _member_ids(session, snapshot_id, row.id)
    if row.status == "confirmed" and not body.acknowledge:
        # What the customer has seen: the old baseline with their own changes. Other resources
        # new since they confirmed stay "new" until they mark them as seen.
        baseline = sorted((set(row.baseline or ()) | (added & set(held))) - removed)
    else:
        baseline = held
    await session.execute(SET_BASELINE, {"g": row.id, "baseline": baseline})
    after: dict[str, Any] = {"members": len(held)}
    if name != row.name:
        after["name"] = name
    if added or removed:
        after |= {"included": len(added), "excluded": len(removed)}
    if body.acknowledge:
        after["acknowledged"] = True
    await _audit(
        session, request, access, "map.group_edited", row.id,
        before={"name": row.name, "status": row.status}, after=after,
    )  # fmt: skip
    return await _detail(session, access.tenant_id, row.id)


@router.post("/map/applications/{group_id}/confirm", response_model=GroupDetail)
async def confirm_application(
    group_id: uuid.UUID, body: VersionBody, request: Request, access: MemberAccess, session: Session
) -> GroupDetail:
    row, snapshot_id = await _locked_group(session, access, group_id, body.version)
    if row.status != "suggested":
        raise _conflict(NOT_SUGGESTED)
    await session.execute(CONFIRM, {"g": row.id, "u": access.user.id})
    await build.regroup(session, access.tenant_id, snapshot_id)
    held = await _member_ids(session, snapshot_id, row.id)
    await session.execute(SET_BASELINE, {"g": row.id, "baseline": held})
    await _audit(
        session, request, access, "map.group_confirmed", row.id,
        after={"name": row.name, "signal": row.signal, "edited": row.edited, "members": len(held)},
    )  # fmt: skip
    return await _detail(session, access.tenant_id, row.id)


@router.post("/map/applications/{group_id}/reject", response_model=GroupDetail)
async def reject_application(
    group_id: uuid.UUID, body: VersionBody, request: Request, access: MemberAccess, session: Session
) -> GroupDetail:
    """A suggestion only: a confirmed group is restored to a suggestion first (Unconfirm)."""
    row, snapshot_id = await _locked_group(session, access, group_id, body.version)
    if row.status != "suggested":
        raise _conflict(NOT_SUGGESTED)
    held = await _member_ids(session, snapshot_id, row.id)
    await session.execute(
        REJECT, {"g": row.id, "u": access.user.id, "into": None, "baseline": held}
    )
    await build.regroup(session, access.tenant_id, snapshot_id)
    await _audit(
        session, request, access, "map.group_rejected", row.id,
        after={"name": row.name, "signal": row.signal, "members": len(held)},
    )  # fmt: skip
    return await _detail(session, access.tenant_id, row.id)


@router.post("/map/applications/{group_id}/restore", response_model=GroupDetail)
async def restore_application(
    group_id: uuid.UUID, body: VersionBody, request: Request, access: MemberAccess, session: Session
) -> GroupDetail:
    """Rejected back to suggested, or confirmed back to suggested (Unconfirm). ``edited`` and the
    answers are kept."""
    row, snapshot_id = await _locked_group(session, access, group_id, body.version)
    if row.status == "suggested":
        raise _conflict(NOTHING_TO_RESTORE)
    await session.execute(RESTORE, {"g": row.id})
    await build.regroup(session, access.tenant_id, snapshot_id)
    await _audit(
        session, request, access, "map.group_restored", row.id,
        before={"status": row.status}, after={"name": row.name, "status": "suggested"},
    )  # fmt: skip
    return await _detail(session, access.tenant_id, row.id)


@router.post("/map/applications/{group_id}/merge", response_model=GroupDetail)
async def merge_applications(
    group_id: uuid.UUID, body: MergeBody, request: Request, access: MemberAccess, session: Session
) -> GroupDetail:
    """The others' rules join this group's (``any_of``, includes and excludes); each other group
    is rejected with ``merged_into`` set. A merge is an edit (F2)."""
    t = access.tenant_id
    target = await _group(session, t, group_id)
    others = [await _group(session, t, o.id) for o in body.others]  # 404: another workspace
    # Another connection's group is a 404 before any lock: two connections are never locked
    # together (a merge the other way round would wait on this one).
    if any(o.connection_id != target.connection_id for o in others):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Group not found")
    snapshot_id = await _lock(session, t, target.connection_id)
    wanted = {o.id: o.version for o in body.others}
    if group_id in wanted or len(wanted) != len(body.others):
        raise _conflict(MERGE_SELF)
    for gid in sorted([group_id, *wanted], key=str):
        await session.execute(LOCK_GROUP, {"g": gid, "t": t})
    target = await _group(session, t, group_id)
    others = [await _group(session, t, o.id) for o in body.others]
    if target.version != body.version or any(o.version != wanted[o.id] for o in others):
        raise _conflict(CHANGED)
    if any(g.shared for g in (target, *others)):
        raise _conflict(SHARED_FIXED)
    if any(g.status == "rejected" for g in (target, *others)):
        raise _conflict(MERGE_STATUS)
    rules = [_rules(g) for g in (target, *others)]
    if any(r is None for r in rules):
        raise _conflict(MERGE_TOO_WIDE)
    try:
        merged = merge(rules[0], [r for r in rules[1:] if r is not None])  # type: ignore[arg-type]
    except ValidationError as exc:
        raise _conflict(MERGE_TOO_WIDE) from exc
    for other in others:
        held = await _member_ids(session, snapshot_id, other.id)
        await session.execute(
            REJECT, {"g": other.id, "u": access.user.id, "into": target.id, "baseline": held}
        )
    await session.execute(
        EDIT,
        {
            "g": target.id,
            "name": target.name,
            "rules": json.dumps(merged.dump(), sort_keys=True),
            "changed": True,
        },
    )
    await session.execute(MERGED_INTO_CONFIRMED, {"g": target.id})
    await build.regroup(session, t, snapshot_id)
    held = await _member_ids(session, snapshot_id, target.id)
    if target.status == "confirmed":
        baseline = sorted(set(target.baseline or ()) | set(held))  # the customer chose these
    else:
        baseline = held
    await session.execute(SET_BASELINE, {"g": target.id, "baseline": baseline})
    await _audit(
        session, request, access, "map.group_merged", target.id,
        after={"name": target.name, "others": [str(o.id) for o in others], "members": len(held)},
    )  # fmt: skip
    return await _detail(session, t, target.id)


@router.get("/map/settings", response_model=MapSettings)
async def map_settings(access: ViewerAccess, session: Session) -> MapSettings:
    row = (await session.execute(SELECT_SETTINGS, {"t": access.tenant_id})).first()
    if row is None:
        return MapSettings(
            app_tag_keys=list(DEFAULT_SETTINGS.app_tag_keys),
            env_tag_keys=list(DEFAULT_SETTINGS.env_tag_keys),
        )
    return MapSettings(app_tag_keys=list(row.app_tag_keys), env_tag_keys=list(row.env_tag_keys))


@router.put("/map/settings", response_model=SettingsSaved)
async def put_map_settings(
    body: MapSettings, request: Request, access: AdminAccess, session: Session
) -> SettingsSaved:
    """The ordered tag keys grouping reads. Each mapped connection is regrouped by a job once
    this commits (a connection whose newest snapshot is still being built regroups with the
    new keys when its build ends), so the answer says how many are updating."""
    t = access.tenant_id
    before = await map_settings(access, session)
    await session.execute(
        UPSERT_SETTINGS,
        {"t": t, "a": body.app_tag_keys, "e": body.env_tag_keys, "u": access.user.id},
    )
    connections = [r.id for r in (await session.execute(MAPPED, {"t": t})).all()]
    for connection_id in connections:
        regroup_after_commit(session, t, connection_id)
    await audit.record(
        session,
        tenant_id=t,
        actor=user_actor(request, access.user.id),
        action="map.settings_changed",
        target_type="tenant",
        target_id=str(t),
        before=before.model_dump(by_alias=True),
        after={**body.model_dump(by_alias=True), "regrouping": len(connections)},
    )
    return SettingsSaved(
        app_tag_keys=body.app_tag_keys,
        env_tag_keys=body.env_tag_keys,
        regrouping=len(connections),
    )


ENUMS = ("live", "downtime", "sensitivity", "busiest")
#: Questions 5 and 6 (Task 22): audited when deployment advice is on.
DEPLOY_ENUMS = ("replaceable", "first_request_delay")


@router.put("/map/applications/{group_id}/answers", response_model=AnswersDeploy | Answers)
async def put_answers(
    group_id: uuid.UUID, body: AnswersBody, request: Request, access: MemberAccess, session: Session
) -> Answers:
    """The four questions (ADR-023 section 4), stored and editable; until all four are given,
    stage 5 shows only the moves that are safe without them. Confirmed, non-shared groups only.

    With deployment advice on for the workspace, questions 5 and 6 too (Task 22): a key left out
    keeps the stored answer, an explicit null clears it, and a change to either queues the
    application's report once the save commits. Without it they are ignored (never stored)."""
    t = access.tenant_id
    deploy = get_settings().deploy_enabled(t)
    await _group(session, t, group_id)
    await session.execute(LOCK_GROUP, {"g": group_id, "t": t})
    row = await _group(session, t, group_id)
    if row.status != "confirmed" or row.shared:
        raise _conflict(NOT_ANSWERABLE)
    before = answers_of(row, deploy=deploy)
    if (before.answered_at if before is not None else None) != body.answered_at:
        raise _conflict(ANSWERS_CHANGED)
    given = body.model_fields_set if deploy else set()
    stored = (
        await session.execute(
            UPSERT_ANSWERS,
            {
                "g": group_id,
                "t": t,
                "live": body.live,
                "downtime": body.downtime,
                "sensitivity": body.sensitivity,
                "busiest": body.busiest,
                "tz": body.busiest_tz,
                "replaceable": body.replaceable if "replaceable" in given else None,
                "first_request_delay": (
                    body.first_request_delay if "first_request_delay" in given else None
                ),
                "set_r": "replaceable" in given,
                "set_f": "first_request_delay" in given,
                "u": access.user.id,
            },
        )
    ).one()
    after = answers_of(stored, deploy=deploy)
    assert after is not None  # the upsert returns the row it wrote
    keys = ENUMS + DEPLOY_ENUMS if deploy else ENUMS
    # Any answer change queues the report (#174 review M3): it reads all of them (vetoes,
    # moves, the busiest-hours time zone). report_after_commit queues only when deployment
    # advice is on and jobs run queued.
    if deploy and any(getattr(before, k, None) != getattr(after, k) for k in (*keys, "busiest_tz")):
        report_after_commit(session, t, group_id)
    await audit.record(
        session,
        tenant_id=t,
        actor=user_actor(request, access.user.id),
        action="map.answers_changed",
        target_type="map_group",
        target_id=str(group_id),
        before={k: getattr(before, k) for k in keys} if row.has_answers else None,
        after={**{k: getattr(after, k) for k in keys}, "complete": after.complete},
    )
    return after
