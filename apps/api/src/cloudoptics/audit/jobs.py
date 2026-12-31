"""The daily audit anchor (``audit/anchor.py``, ADR-037)."""

from __future__ import annotations

import procrastinate

blueprint = procrastinate.Blueprint()


@blueprint.periodic(cron="17 3 * * *")
@blueprint.task(name="audit.anchor", queue="connections", queueing_lock="audit.anchor")
async def anchor_daily(timestamp: int) -> int:
    """Daily at 03:17 UTC: check every audit chain, then record their heads in S3. Returns
    how many chains did not match (0 when the job is off)."""
    from cloudoptics.audit import anchor

    outcome = await anchor.run()
    return len(outcome.not_matching) if outcome else 0
