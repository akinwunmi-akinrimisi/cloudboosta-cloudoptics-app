"""Group membership rules (schema 1) and seed keys (ADR-023 section 4; stage 2 Task 4)."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from cloudoptics.costmap.rules import (
    RULES_SCHEMA,
    GroupRules,
    Match,
    StackKey,
    TagKey,
    merge,
    seed_key,
)

APP = "arn:aws:servicecatalog:us-east-1:111122223333:/applications/0abc"
STACK = StackKey(account_id="111122223333", region="us-east-1", root_stack_name="shop-prod")
TAG = TagKey(app_key="app", app="shop", env_key="env", env="prod")


def test_rules_round_trip_with_schema_alias() -> None:
    rules = GroupRules(match=Match(stack=STACK), include=["n-1"])
    dumped = rules.model_dump(mode="json", by_alias=True)
    assert dumped["schema"] == RULES_SCHEMA == 1
    assert GroupRules.model_validate(dumped) == rules


def test_rules_reject_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        GroupRules.model_validate({"schema": 1, "match": {}, "status": "confirmed"})
    with pytest.raises(ValidationError):
        GroupRules.model_validate({"schema": 1, "match": {"vpc": "vpc-1"}})
    with pytest.raises(ValidationError):
        GroupRules.model_validate(
            {"schema": 1, "match": {"tag": {"app_key": "app", "app": "x", "owner": "me"}}}
        )
    with pytest.raises(ValidationError):
        GroupRules.model_validate({"schema": 2, "match": {}})


def test_rules_bounds() -> None:
    GroupRules(match=Match(), include=[f"n-{i}" for i in range(500)])
    with pytest.raises(ValidationError):
        GroupRules(match=Match(), include=[f"n-{i}" for i in range(501)])
    with pytest.raises(ValidationError):
        GroupRules(match=Match(), exclude=[f"n-{i}" for i in range(501)])
    Match(any_of=[Match(stack=STACK)] * 20)
    with pytest.raises(ValidationError):
        Match(any_of=[Match(stack=STACK)] * 21)
    with pytest.raises(ValidationError):
        Match(any_of=[Match(any_of=[Match(stack=STACK)])])  # one level only
    with pytest.raises(ValidationError):
        TagKey(app_key="", app="shop")
    with pytest.raises(ValidationError):
        TagKey(app_key="k" * 129, app="shop")
    with pytest.raises(ValidationError):
        StackKey(account_id="12", region="us-east-1", root_stack_name="x")
    with pytest.raises(ValidationError):
        GroupRules(match=Match(), include=["x" * 2049])


def test_seed_keys_stable_and_distinct() -> None:
    keys = {
        seed_key("awsApplication", Match(aws_application=APP)),
        seed_key("stack", Match(stack=STACK)),
        seed_key("tag", Match(tag=TAG)),
        seed_key("tag", Match(tag=TagKey(app_key="app", app="shop"))),
        seed_key("tag", Match(tag=TagKey(app_key="app", app="shop", env_key="env", env="dev"))),
        seed_key("component", Match(component_seed="111122223333:us-east-1:i-1")),
        seed_key("manual", Match(), manual_id=uuid.UUID(int=1)),
        seed_key("shared", vpc=("111122223333", "us-east-1", "vpc-1")),
    }
    assert keys == {
        f"awsApplication:{APP}",
        "stack:111122223333:us-east-1:shop-prod",
        "tag:app=shop|env=prod",
        "tag:app=shop",
        "tag:app=shop|env=dev",
        "component:111122223333:us-east-1:i-1",
        f"manual:{uuid.UUID(int=1)}",
        "shared:111122223333:us-east-1:vpc-1",
    }
    # Stable: the same match always gives the same key.
    assert seed_key("tag", Match(tag=TAG)) == seed_key(
        "tag", Match.model_validate({"tag": TAG.model_dump()})
    )
    with pytest.raises(ValueError):
        seed_key("stack", Match(tag=TAG))
    with pytest.raises(ValueError):
        seed_key("guess", Match())


def test_merge_rules_union() -> None:
    a = GroupRules(match=Match(stack=STACK), include=["n-1"], exclude=["n-9"])
    b = GroupRules(match=Match(tag=TAG), include=["n-2", "n-1"], exclude=["n-8"])
    c = GroupRules(match=Match(aws_application=APP, any_of=[Match(component_seed="n-5")]))
    merged = merge(a, [b, c])
    assert merged.match.stack == STACK  # the target keeps its own match
    assert merged.match.any_of == [
        Match(tag=TAG),
        Match(aws_application=APP),
        Match(component_seed="n-5"),
    ]
    assert merged.include == ["n-1", "n-2"]
    assert merged.exclude == ["n-8", "n-9"]
    # Merging the same group twice adds nothing.
    assert merge(merged, [b]) == merged
