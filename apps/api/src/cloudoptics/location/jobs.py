"""``location.prices``: fetch the Price List refs the region planner could not answer (ADR-035 §4).

The planner route never calls AWS. It queues this job with the refs it is missing (at most
``MAX_REFS``, one queued job at a time: a second ask while one waits is dropped and comes back on
the next visit). The job fetches them with the existing price source
(``costmap.price_source.refresh_prices``: our own account, all or nothing per service and Region,
paced under the Price List throttle) and records the ones AWS lists no product for
(``aws_price_miss``), exactly as ``pricing.missing_refs`` does for S5b reports. Prices are public:
no workspace data is read or written. While ``data_location`` is off it does nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime

import procrastinate
import structlog

from cloudoptics.costmap import price_source
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.location import places
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.settings import get_settings

blueprint = procrastinate.Blueprint()
log = structlog.get_logger(__name__)

PRICES_TASK = "location:location.prices"
MAX_REFS = 100
_SERVICE = re.compile(r"^[A-Za-z0-9]{2,64}$")
_USAGE = re.compile(r"^[A-Za-z0-9.:_/()+-]{1,200}$")

Ref = tuple[str, str, str]


def valid_refs(raw: Sequence[Sequence[str]]) -> list[Ref]:
    """(service, bare usage type, Region) refs, checked: a known service code shape, a usage
    type of Price List characters, and a Region or Local Zone AWS lists (``places``)."""
    out: list[Ref] = []
    for item in raw:
        if len(item) != 3:
            continue
        service, usage, region = (str(v) for v in item)
        if _SERVICE.match(service) and _USAGE.match(usage) and region in places.PLACES:
            out.append((service, usage, region))
    return sorted(set(out))[:MAX_REFS]


async def defer_prices(refs: set[Ref]) -> bool:
    """Queue the fetch (queue mode only: inline jobs, as in tests and local runs, fetch
    nothing). Returns whether a job was asked for."""
    settings = get_settings()
    wanted = valid_refs(sorted(refs))
    if not settings.data_location or settings.jobs_mode != "queue" or not wanted:
        return False
    from cloudoptics.platform.jobs import defer_once, get_job_app

    await defer_once(get_job_app(), PRICES_TASK, "location.prices", refs=json.dumps(wanted))
    return True


async def prices_run(
    raw: Sequence[Sequence[str]],
    *,
    fetch: price_source.Fetch | None = None,
    now: datetime | None = None,
) -> int:
    """Fetch ``raw``'s refs and remember those AWS lists none for. Returns the number of
    (service, Region) groups written. A failure to reach our account or the Price List writes
    nothing: the refs are asked for again on the next visit."""
    if not get_settings().data_location:
        return 0
    at = now or datetime.now(UTC)
    wanted = {
        price_source.ref_key(ref, region): (ref, region)
        for service, usage, region in valid_refs(raw)
        for ref in [PriceRef(service=service, filters={"usagetype__bare": usage})]
    }
    if not wanted:
        return 0
    async with get_sessionmaker()() as db:
        try:
            refs = list(wanted.values())
            result = await price_source.refresh_prices(db, refs, fetch=fetch, now=at)
        except Exception as exc:  # ours_session or the fetch itself: asked again later
            # The type only: a message can carry app output (public CI logs).
            log.error("location.prices.fetch_failed", refs=len(wanted), error=type(exc).__name__)
            return 0
        async with db.begin():
            await price_source.record_misses(db, price_source.misses_of(result, wanted), at)
    log.info("location.prices", refs=len(wanted), ok=len(result.ok), failed=len(result.failed))
    return len(result.ok)


@blueprint.task(name="location.prices", queue="costmap", retry=0)
async def prices(refs: str) -> int:
    return await prices_run(json.loads(refs))
