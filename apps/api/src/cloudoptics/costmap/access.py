"""Can Cloudoptics read the customer's architecture? The map role check (ADR-023 section 8).

The map role is optional (``EnableApplicationMap``), so this check is reported beside the
billing checks but never changes a connection's status or health (standards S4). The role
assumed is always ``aws.map_role_arn(<verified account>)``, never an ARN a callback carried.
Only a definite denial means the role is gone; throttling, server errors and network
problems mean "couldn't check", and leave the stored state as it was.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.connectors.aws import about_us
from cloudoptics.connectors.validation import Check

CHECK_ID = "map_role"
CHECK_LABEL = "Read your architecture"
FIX = "Update the Cloudoptics stack and set EnableApplicationMap to true."

# A definite answer that the role (or its permission) is not there. Same meaning as billing's
# ``service.ROLE_GONE`` and ``validation._denied``. InvalidClientTokenId is left out on
# purpose: it says our own broker credentials are bad, not that the customer's role is gone,
# so one fault on our side must never mark every map lost. For the same reason a code here
# about our own credentials (``aws.about_us``: the broker's renewal refused keeps AWS's
# AccessDenied) is "couldn't check" (#221 review).
DENIED_CODES = {
    "AccessDenied",
    "AccessDeniedException",
    "UnauthorizedOperation",
    "NoSuchEntity",
    "NoSuchEntityException",
}
CHECK_REGION = "us-east-1"

# A compare-and-set on the value the check started from: if a callback or another validation
# changed it meanwhile, nothing is written (0 rows) and the newer value stands.
SET_MAP_ACCESS = text(
    "UPDATE cloud_connection SET map_access = :new, map_checked_at = now() "
    "WHERE id = :c AND status <> 'disconnected' AND map_access = :previous "
    "RETURNING tenant_id"
)
CURRENT_MAP_ACCESS = text("SELECT map_access FROM cloud_connection WHERE id = :c")


def check_map_access(open_session: Callable[[], Any]) -> Check:
    """Assume the map role and make one cheap read (blocking: run it in a thread)."""
    try:
        session = open_session()
        session.client("ec2", CHECK_REGION).describe_vpcs(MaxResults=5)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", "ClientError"))
        if code in DENIED_CODES and not about_us(exc):
            return Check(
                CHECK_ID,
                CHECK_LABEL,
                "error",
                "We could not read your architecture with the map role.",
                FIX,
            )
    except BotoCoreError:
        pass  # timeouts and connection errors: nothing was decided
    else:
        return Check(CHECK_ID, CHECK_LABEL, "ok", "Architecture readable.")
    return Check(
        CHECK_ID,
        CHECK_LABEL,
        "warning",
        "We couldn't check the map role just now.",
        "We will check again automatically.",
    )


async def apply_map_check(
    session: AsyncSession, connection_id: uuid.UUID, check: Check, previous: str
) -> str:
    """Store the check's outcome; returns the new ``map_access``.

    ok: on. error: lost if it was on, else it stays requested. warning (couldn't check): no
    change. ``map_checked_at`` is always set. Becoming on starts the first discovery once the
    caller's transaction commits (``costmap.jobs.discover_after_commit``), for every caller.
    """
    new = previous
    if check.status == "ok":
        new = "on"
    elif check.status == "error" and previous == "on":
        new = "lost"
    tenant_id = (
        await session.execute(
            SET_MAP_ACCESS, {"new": new, "previous": previous, "c": connection_id}
        )
    ).scalar_one_or_none()
    if tenant_id is None:  # changed or disconnected while the check ran: the stale write drops
        current = (await session.execute(CURRENT_MAP_ACCESS, {"c": connection_id})).scalar()
        return str(current or previous)
    if new != previous:
        await audit.record(
            session,
            tenant_id=tenant_id,
            actor=Actor(type="system"),
            action="connection.map_turned_on" if new == "on" else "connection.map_lost",
            target_type="cloud_connection",
            target_id=str(connection_id),
            before={"mapAccess": previous},
            after={"mapAccess": new},
        )
    if new == "on" and previous != "on":
        # Only once this transaction commits: before that, a discovery (inline, or a worker
        # that picks the job up at once) would still read the old value and skip. Queue mode
        # defers the job then; inline mode runs the discovery then (costmap.jobs).
        from cloudoptics.costmap.jobs import discover_after_commit

        discover_after_commit(session, tenant_id, connection_id)
    return new
