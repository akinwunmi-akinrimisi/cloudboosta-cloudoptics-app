"""Daily anchors of the audit chains' heads, outside the database (ADR-037).

The chain hash is unkeyed SHA-256 (``audit.log``), so anyone can re-verify an export without a
secret; it shows a change only up to the last head recorded outside the database. Once a day
``audit:audit.anchor`` checks every chain and writes one anchor object to S3: for each chain,
its head (chain, last id, ``row_hash``). The bucket has Object Lock in compliance mode with a
default retention, so no one can change or delete an anchor until its retention ends.

A chain fails its check when it does not verify (``verify_chain``), or when the newest anchor
names it and its row with the anchored id is missing or has another ``row_hash``. A failed
check is logged at ERROR (``audit chain ... does not match``), and the new anchor keeps that
chain's anchored head, not the database's, so the check fails again each day until someone
has looked: accepting the chain as it now is takes a newer anchor written by hand (ADR-037).

The job reads S3 before and after its database work, never during it (ADR-029 §8). Each
chain is read in one read-only snapshot: a workspace's in its own scope, the platform's in
the staff console's (``app.support_console``), the only scope that shows platform rows.

Off until ``CLOUDOPTICS_AUDIT_ANCHOR_BUCKET`` is set: without a bucket the job logs one line
and does nothing else.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from cloudoptics.audit.log import verify_chain
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

PREFIX = "audit-anchors/"
PLATFORM = "platform"
FORMAT = 1
_HASH = re.compile(r"[0-9a-f]{64}")

CHAIN_TENANTS = text("SELECT t FROM audit_chain_tenants() AS t ORDER BY t")
SNAPSHOT = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
CONSOLE_SCOPE = text("SELECT set_config('app.support_console', 'on', true)")
HEAD = text(
    "SELECT id, row_hash FROM audit_log WHERE tenant_id IS NOT DISTINCT FROM :t "
    "ORDER BY id DESC LIMIT 1"
)
ROW_HASH = text(
    "SELECT row_hash FROM audit_log WHERE id = :id AND tenant_id IS NOT DISTINCT FROM :t"
)


class AnchorError(Exception):
    """The newest anchor object cannot be read as one."""


@dataclass(frozen=True)
class Head:
    last_id: int
    row_hash: str  # hex


@dataclass
class Outcome:
    key: str | None = None  # the anchor written
    chains: int = 0
    not_matching: list[str] = field(default_factory=list)


def _store() -> Any:
    """S3 through the broker credentials (connectors/aws.py), in the bucket's Region."""
    from cloudoptics.connectors.service import get_session_factory

    return get_session_factory().broker_client("s3", get_settings().audit_anchor_region)


async def run(now: datetime | None = None) -> Outcome | None:
    """Check every chain against the newest anchor, then write a new anchor."""
    bucket = get_settings().audit_anchor_bucket
    if not bucket:
        log.info("audit anchor off: CLOUDOPTICS_AUDIT_ANCHOR_BUCKET is not set")
        return None
    now = now or datetime.now(UTC)
    store = _store()
    try:
        newest_key, anchored = await asyncio.to_thread(_newest, store, bucket)
    except AnchorError as exc:
        log.error("audit anchor not written: %s", exc)
        return Outcome()
    outcome = Outcome()
    heads: dict[str, Head] = {}
    for chain in sorted({PLATFORM, *(await _tenant_chains()), *anchored}):
        before = anchored.get(chain)
        head, matches = await _check(chain, before)
        if matches:
            if head is not None:
                heads[chain] = head
            continue
        outcome.not_matching.append(chain)
        log.error(
            "audit chain %s does not match: %s",
            chain,
            "it does not verify"
            if before is None
            else f"the row with id {before.last_id} of anchor {newest_key} is changed or gone",
        )
        if before is not None:
            heads[chain] = before  # the last head known good, until someone has looked
    outcome.key = f"{PREFIX}{now.astimezone(UTC):%Y-%m-%dT%H%M%SZ}.json"
    outcome.chains = len(heads)
    body = json.dumps(
        {
            "format": FORMAT,
            "writtenAt": now.astimezone(UTC).isoformat(),
            "chains": {
                c: {"lastId": h.last_id, "rowHash": h.row_hash} for c, h in sorted(heads.items())
            },
        },
        sort_keys=True,
    ).encode()
    await asyncio.to_thread(_put, store, bucket, outcome.key, body)
    log.info(
        "audit anchor %s written: %d chains, %d not matching",
        outcome.key,
        outcome.chains,
        len(outcome.not_matching),
    )
    return outcome


async def _tenant_chains() -> list[str]:
    async with get_sessionmaker()() as session, session.begin():
        return [str(t) for t in (await session.execute(CHAIN_TENANTS)).scalars()]


async def _check(chain: str, anchored: Head | None) -> tuple[Head | None, bool]:
    """The chain's head and whether it verifies and still holds the anchored row."""
    tenant = None if chain == PLATFORM else uuid.UUID(chain)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(SNAPSHOT)
        if tenant is None:
            await session.execute(CONSOLE_SCOPE)
        else:
            await scope(session, tenant_id=tenant)
        matches = await verify_chain(session, tenant)
        if matches and anchored is not None:
            row = await session.execute(ROW_HASH, {"id": anchored.last_id, "t": tenant})
            stored = row.scalar_one_or_none()
            matches = stored is not None and bytes(stored).hex() == anchored.row_hash
        newest = (await session.execute(HEAD, {"t": tenant})).one_or_none()
    head = Head(int(newest.id), bytes(newest.row_hash).hex()) if newest else None
    return head, matches


def _newest(store: Any, bucket: str) -> tuple[str | None, dict[str, Head]]:
    """The newest anchor's key and heads (keys sort by the time they were written)."""
    newest: str | None = None
    args: dict[str, Any] = {"Bucket": bucket, "Prefix": PREFIX}
    while True:
        page = store.list_objects_v2(**args)
        for item in page.get("Contents", []):
            key = item["Key"]
            if key.endswith(".json") and (newest is None or key > newest):
                newest = key
        if not page.get("IsTruncated"):
            break
        args["ContinuationToken"] = page["NextContinuationToken"]
    if newest is None:
        return None, {}
    body = store.get_object(Bucket=bucket, Key=newest)["Body"].read()
    return newest, _heads(newest, body)


def _heads(key: str, body: bytes) -> dict[str, Head]:
    try:
        doc = json.loads(body)
        if doc["format"] != FORMAT or not isinstance(doc["chains"], dict):
            raise AnchorError(f"{key} is not a format {FORMAT} anchor")
        heads = {}
        for chain, head in doc["chains"].items():
            last_id, row_hash = head["lastId"], head["rowHash"]
            if chain != PLATFORM:
                uuid.UUID(chain)
            if not (isinstance(last_id, int) and isinstance(row_hash, str)):
                raise AnchorError(f"{key} has a malformed head for {chain}")
            if not _HASH.fullmatch(row_hash):
                raise AnchorError(f"{key} has a malformed hash for {chain}")
            heads[chain] = Head(last_id, row_hash)
        return heads
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise AnchorError(f"{key} cannot be read ({type(exc).__name__})") from None


def _put(store: Any, bucket: str, key: str, body: bytes) -> None:
    # Object Lock needs an integrity header on every upload (S3 user guide, "Uploading
    # objects to an Object Lock enabled bucket"); the bucket's default retention applies.
    store.put_object(
        Bucket=bucket,
        Key=key,
        Body=body,
        ContentType="application/json",
        ChecksumAlgorithm="SHA256",
    )
