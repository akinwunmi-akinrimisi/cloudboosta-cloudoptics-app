"""``location.prices``: fetch the Price List refs the region planner could not answer (ADR-035 §4).

The planner route never calls AWS. It queues this job with the refs it is missing (at most
``MAX_REFS``, one queued job at a time: a second ask while one waits is folded into it, and the
page says so). The job fetches them with the existing price source
(``costmap.price_source.refresh_prices``: our own account, all or nothing per service and Region,
paced under the Price List throttle, one writer per service and Region at a time) and records
the ones AWS lists no product for (``aws_price_miss``), exactly as ``pricing.missing_refs`` does
for S5b reports. Prices are public: no workspace data is read or written. While
``data_location`` is off it does nothing.

**Cooldown** (review #227 round 2 S1). Each ask is remembered per ref with its time and outcome
(``aws_price_attempt``): a throttle, an access refusal, a partial, mixed or older version, our own
writers contending (``group_busy``), the page cap, a failure outside the fetch (a deadlock, a lost
connection: its exception type only), or the job's deadline stopping it (``cancelled``). A ref
whose last ask failed is not asked for again, by the page or by the job, for
``price_source.ATTEMPT_COOLDOWN`` (one hour), so no reader can keep our account's Price List
budget busy.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal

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

#: What the page did about the prices it lacks (review #227 round 2 N3, N4, S1).
Ask = Literal["none", "asked", "waiting", "cooling_down", "not_asked"]
ASK_TEXT: dict[str, str | None] = {
    "none": None,
    "asked": "Some prices weren't fetched yet. We've asked for them: look again in a few minutes.",
    "waiting": (
        "Some prices weren't fetched yet. A fetch is already waiting to run: look again in a few"
        " minutes."
    ),
    "cooling_down": "Some prices couldn't be fetched in the last hour. We'll ask again after that.",
    "not_asked": (
        "Some prices weren't fetched yet, and they weren't asked for this time. Look again later."
    ),
}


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


def price_ref(service: str, usage: str) -> PriceRef:
    """The Price List ref of a bare usage type (the planner's ``ref_for``)."""
    return PriceRef(service=service, filters={"usagetype__bare": usage})


def key_of(ref: Ref) -> tuple[str, str, str]:
    """A planner ref's ``price_source.ref_key``, as ``aws_price_attempt`` and the misses key it."""
    service, usage, region = ref
    return price_source.ref_key(price_ref(service, usage), region)


async def defer_prices(refs: set[Ref]) -> Ask:
    """Queue the fetch (queue mode only: inline jobs, as in tests and local runs, fetch
    nothing) and say what happened: ``asked``, ``waiting`` (a fetch already queued took this
    one in), ``not_asked`` (off, inline, or no ref passed the checks) or ``none`` (no refs)."""
    if not refs:
        return "none"
    settings = get_settings()
    wanted = valid_refs(sorted(refs))
    if not settings.data_location or settings.jobs_mode != "queue" or not wanted:
        return "not_asked"
    from cloudoptics.platform.jobs import defer_once, get_job_app

    refs_json = json.dumps(wanted)
    queued = await defer_once(get_job_app(), PRICES_TASK, "location.prices", refs=refs_json)
    return "asked" if queued else "waiting"


async def prices_run(
    raw: Sequence[Sequence[str]],
    *,
    fetch: price_source.Fetch | None = None,
    now: datetime | None = None,
) -> int:
    """Fetch ``raw``'s refs, but those whose last ask failed within the cooldown, and remember
    each ask's outcome and the refs AWS lists none for. Returns the number of (service, Region)
    groups written. A failure writes no price: its refs wait out the cooldown."""
    if not get_settings().data_location:
        return 0
    at = now or datetime.now(UTC)
    refs = valid_refs(raw)
    if not refs:
        return 0
    async with get_sessionmaker()() as db:
        async with db.begin():
            cooling = await price_source.recent_attempts(db, sorted({r[2] for r in refs}), at)
        wanted = {
            key_of(ref): (price_ref(ref[0], ref[1]), ref[2])
            for ref in refs
            if key_of(ref) not in cooling
        }
        if not wanted:
            log.info("location.prices.cooling_down", refs=len(refs))
            return 0
        try:
            asks = list(wanted.values())
            result = await price_source.refresh_prices(db, asks, fetch=fetch, now=at)
        except asyncio.CancelledError:
            # The job's deadline (platform.jobs.deadline_middleware) cancels a long fetch, and
            # ``except Exception`` never sees it (review #239 N1): the ask still counts, so the
            # next one waits out the cooldown instead of repeating it. Recorded on a session of
            # its own (this one may be mid-statement), shielded, then the cancel goes on.
            log.error("location.prices.cancelled", refs=len(wanted))
            await asyncio.shield(_record_cancelled(list(wanted), at))
            raise
        except Exception as exc:  # ours_session, the fetch itself, a deadlock: asked again later
            # The type only: a message can carry app output (public CI logs).
            error = type(exc).__name__
            log.error("location.prices.fetch_failed", refs=len(wanted), error=error)
            try:
                async with db.begin():
                    await price_source.record_attempts(db, dict.fromkeys(wanted, error), at)
            except Exception as again:  # the connection itself gone: the next ask retries
                log.error("location.prices.attempt_not_recorded", error=type(again).__name__)
            return 0
        async with db.begin():
            await price_source.record_misses(db, price_source.misses_of(result, wanted), at)
            await price_source.record_attempts(db, price_source.outcomes_of(result, wanted), at)
    log.info("location.prices", refs=len(wanted), ok=len(result.ok), failed=len(result.failed))
    return len(result.ok)


async def _record_cancelled(keys: Sequence[tuple[str, str, str]], at: datetime) -> None:
    """Remember a cancelled ask ("cancelled"), so its refs wait out the cooldown."""
    try:
        async with get_sessionmaker()() as db, db.begin():
            await price_source.record_attempts(db, dict.fromkeys(keys, "cancelled"), at)
    except Exception as exc:  # the database itself gone: the next ask retries
        log.error("location.prices.attempt_not_recorded", error=type(exc).__name__)


@blueprint.task(name="location.prices", queue="costmap", retry=0)
async def prices(refs: str) -> int:
    return await prices_run(json.loads(refs))
