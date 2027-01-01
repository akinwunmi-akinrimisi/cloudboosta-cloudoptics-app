"""One rendered alert, several senders (ADR-039 §7). Pure.

``Alert`` is the message with no channel in it: what jumped, where, when in the workspace's
time, the estimate and usual, and the notes every channel must carry (an estimate, not a charge;
why the bill comes later). ``email`` renders it for the email sender; a Slack, Teams or
WhatsApp sender (4b-CHAN) renders the same ``Alert``.
"""

from __future__ import annotations

import html
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from zoneinfo import ZoneInfo

from cloudoptics.fx import shown as fx_shown
from cloudoptics.spikes import words


@dataclass(frozen=True)
class Item:
    episode_id: uuid.UUID
    source: str
    item: str
    account: str
    region: str
    started_at: datetime
    last_spike_at: datetime
    ended_at: datetime | None
    estimate_usd: Decimal
    usual_usd: Decimal


@dataclass(frozen=True)
class Alert:
    items: tuple[Item, ...]
    tz: ZoneInfo
    app_url: str


def usd(value: Decimal) -> str:
    """ "USD 26.40": rounded once, half to even (``fx.shown``)."""
    return fx_shown.usd(value).words()


def times(estimate: Decimal, usual: Decimal) -> str:
    if usual <= 0:
        return words.NEW_USE
    ratio = (estimate / usual).quantize(Decimal(1), rounding=ROUND_HALF_EVEN)
    return words.TIMES.format(ratio=f"{ratio:,}")


def what(i: Item) -> str:
    return words.WHAT[i.source].format(item=i.item)


def _local(at: datetime, tz: ZoneInfo) -> str:
    return f"{at.astimezone(tz):%a %d %b, %H:%M} ({tz.key})"


def hour_text(start: datetime, tz: ZoneInfo) -> str:
    """ "Tue 12 Jan, 04:00 to 05:00 (America/New_York)": the hour's start and end converted
    from UTC on their own, so an hour across a clock change reads as the clocks did, with the
    zone's abbreviations then ("01:00 EDT to 01:00 EST")."""
    a, b = start.astimezone(tz), (start + timedelta(hours=1)).astimezone(tz)
    fmt = "%H:%M %Z" if a.utcoffset() != b.utcoffset() else "%H:%M"
    return words.HOUR.format(
        day=f"{a:%a %d %b}", start=a.strftime(fmt), end=b.strftime(fmt), zone=tz.key
    )


def line(i: Item, tz: ZoneInfo) -> str:
    if i.ended_at is not None:
        state = words.ENDED.format(ended=_local(i.ended_at, tz))
    elif i.last_spike_at > i.started_at:
        state = words.ONGOING.format(last=_local(i.last_spike_at + timedelta(hours=1), tz))
    else:
        state = ""
    against = (
        words.USUAL_NONE
        if i.usual_usd <= 0
        else words.AGAINST.format(usual=usd(i.usual_usd), times=times(i.estimate_usd, i.usual_usd))
    )
    if state:
        against = f"{against}; {state}"
    return words.HEAD.format(
        when=hour_text(i.started_at, tz),
        what=what(i),
        account=i.account,
        region=i.region,
        estimate=usd(i.estimate_usd),
        against=against,
    )


def subject(a: Alert) -> str:
    if len(a.items) == 1:
        i = a.items[0]
        return words.SUBJECT_ONE.format(
            what=what(i), estimate=usd(i.estimate_usd), times=times(i.estimate_usd, i.usual_usd)
        )
    return words.SUBJECT_MANY.format(count=len(a.items))


def email(a: Alert) -> tuple[str, str, str]:
    """Subject, text and HTML."""
    heads = [line(i, a.tz) for i in a.items]
    link = a.app_url.rstrip("/")
    settings = words.SETTINGS.format(link=link)
    text = "\n".join(
        [
            words.INTRO,
            *(f"- {h}" for h in heads),
            "",
            words.ESTIMATE_NOTE,
            words.BILL_TIMING,
            "",
            settings,
        ]
    )
    body = (
        f"<p>{html.escape(words.INTRO)}</p>"
        f"<ul>{''.join(f'<li>{html.escape(h)}</li>' for h in heads)}</ul>"
        f"<p>{html.escape(words.ESTIMATE_NOTE)}</p>"
        f"<p>{html.escape(words.BILL_TIMING)}</p>"
        f"<p><small>{html.escape(settings)}</small></p>"
    )
    return subject(a), text, body


def episode_ids(a: Alert) -> Sequence[uuid.UUID]:
    return [i.episode_id for i in a.items]
