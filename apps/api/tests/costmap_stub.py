"""Stubbed boto3 clients for the cost map collectors, with the AC8 allow-list guard (ADR-023 s12).

``stubbed(service)`` builds a real boto3 client with dummy credentials, so request parameters and
Stubber responses are validated against botocore's service model. A hook runs before any request
is built and raises AssertionError when the operation is not in the map role's allow list
(``costmap.permissions``), so a collector can never call something the role may not.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config
from botocore.stub import Stubber

from cloudoptics.costmap.permissions import MAP_ACTIONS, ROLE_OPERATIONS, Role

FIXTURES = Path(__file__).parent / "fixtures" / "aws_map"


def load(name: str) -> dict[str, Any]:
    """A recorded response shape from tests/fixtures/aws_map (see its README for the sources)."""
    data: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return data


def stubbed(service: str, region: str = "us-east-1", role: Role = "map") -> tuple[Any, Stubber]:
    """``role``: which Cloudoptics role the client stands for; only its operations are allowed
    (``ROLE_OPERATIONS``), and map-role calls must also be in ``MAP_ACTIONS``."""
    allowed = ROLE_OPERATIONS[role]
    client = boto3.client(
        service,
        region_name=region,
        aws_access_key_id="testing",
        aws_secret_access_key="testing",  # noqa: S106 - dummy, never sent
        config=Config(retries={"max_attempts": 1}),
    )

    def guard(model: Any, **_: Any) -> None:
        # Explicit raises, not assert statements: python -O must not switch the guard off.
        action = allowed.get((service, model.name))
        if action is None:
            raise AssertionError(f"{service}:{model.name} is not a {role} operation")
        if role == "map" and action not in MAP_ACTIONS:
            raise AssertionError(f"{action} is not in MAP_ACTIONS ({service}:{model.name})")

    # register_first: runs before Stubber's own handlers, so a forbidden call fails with this
    # message even when the Stubber has nothing queued.
    client.meta.events.register_first("before-parameter-build.*.*", guard)
    return client, Stubber(client)
