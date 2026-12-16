"""Group membership rules, schema 1 (ADR-023 section 4; cost map stage 2).

A confirmed application is stored as rules, not as a frozen list, so new resources fall into
place on the next build. A ``Match`` names what an application is made of: an AppRegistry
application, a root CloudFormation stack, an application tag (and environment), or the
network component containing a seed node. Its criteria are a union: a node matches when any
criterion set on the match, or any match in ``any_of`` (a merge), matches it. ``include``
and ``exclude`` are node ids the customer added or removed by hand.

Every model forbids unknown fields (S19), so a client can never smuggle a status or flag in
through the rules. ``seed_key`` gives a group a stable identity across snapshots.

Pure: no I/O and no AWS calls.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

RULES_SCHEMA: Literal[1] = 1
MAX_ANY_OF = 20
MAX_NODES = 500
SIGNALS = ("awsApplication", "stack", "tag", "component", "manual", "shared")

# AWS limits: tag keys 1-128 characters, values 0-256; ARNs up to 2048; stack names up to 128.
TagKeyText = Annotated[str, StringConstraints(min_length=1, max_length=128)]
TagValueText = Annotated[str, StringConstraints(max_length=256)]
NodeId = Annotated[str, StringConstraints(min_length=1, max_length=2048)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StackKey(_Strict):
    account_id: Annotated[str, StringConstraints(pattern=r"^\d{12}$")]
    region: Annotated[str, StringConstraints(pattern=r"^[a-z]{2}(-[a-z]+)+-\d+$")]
    root_stack_name: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class TagKey(_Strict):
    app_key: TagKeyText
    app: TagValueText
    env_key: TagKeyText | None = None
    env: TagValueText | None = None


class Match(_Strict):
    aws_application: NodeId | None = None  # the application ARN (or its applicationTag value)
    stack: StackKey | None = None
    tag: TagKey | None = None
    component_seed: NodeId | None = None  # a node id; the component that contains it
    any_of: list[Match] = Field(default_factory=list, max_length=MAX_ANY_OF)

    @field_validator("any_of")
    @classmethod
    def _one_level(cls, value: list[Match]) -> list[Match]:
        if any(m.any_of for m in value):
            raise ValueError("any_of holds plain matches only (one level)")
        return value

    def criteria(self) -> list[Match]:
        """This match without its ``any_of``, then each ``any_of`` entry."""
        own = self.model_copy(update={"any_of": []})
        return [own, *self.any_of]


class GroupRules(_Strict):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    schema_: Literal[1] = Field(RULES_SCHEMA, alias="schema")
    match: Match
    include: list[NodeId] = Field(default_factory=list, max_length=MAX_NODES)
    exclude: list[NodeId] = Field(default_factory=list, max_length=MAX_NODES)

    def dump(self) -> dict[str, object]:
        """The JSON stored in ``map_group.rules``."""
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)


def seed_key(
    signal: str,
    match: Match | None = None,
    *,
    manual_id: uuid.UUID | None = None,
    vpc: tuple[str, str | None, str | None] | None = None,
) -> str:
    """``awsApplication:<arn>``, ``stack:<acct>:<region>:<root>``,
    ``tag:<app_key>=<app>[|<env_key>=<env>]``, ``component:<seed node_id>``,
    ``manual:<uuid>`` or ``shared:<acct>:<region>:<vpc_id>``."""
    m = match or Match()
    if signal == "awsApplication" and m.aws_application:
        return f"awsApplication:{m.aws_application}"
    if signal == "stack" and m.stack:
        s = m.stack
        return f"stack:{s.account_id}:{s.region}:{s.root_stack_name}"
    if signal == "tag" and m.tag:
        t = m.tag
        env = f"|{t.env_key}={t.env}" if t.env_key and t.env is not None else ""
        return f"tag:{t.app_key}={t.app}{env}"
    if signal == "component" and m.component_seed:
        return f"component:{m.component_seed}"
    if signal == "manual" and manual_id is not None:
        return f"manual:{manual_id}"
    if signal == "shared" and vpc is not None:
        account_id, region, vpc_id = vpc
        return f"shared:{account_id}:{region or 'global'}:{vpc_id or 'none'}"
    raise ValueError(f"no seed key for signal {signal!r} with this match")


def _union(*lists: Sequence[str]) -> list[str]:
    return sorted({x for xs in lists for x in xs})


def merge(target: GroupRules, others: Sequence[GroupRules]) -> GroupRules:
    """The target's rules widened by the others': ``any_of`` gets every other criterion (once),
    and includes and excludes are unioned. The target keeps its own match and seed."""
    own = target.match.criteria()[0]
    extra: list[Match] = list(target.match.any_of)
    for other in others:
        for m in other.match.criteria():
            if m != Match() and m != own and m not in extra:
                extra.append(m)
    widened = own.model_dump() | {"any_of": [m.model_dump() for m in extra]}
    return GroupRules(
        match=Match.model_validate(widened),
        include=_union(target.include, *(o.include for o in others)),
        exclude=_union(target.exclude, *(o.exclude for o in others)),
    )
