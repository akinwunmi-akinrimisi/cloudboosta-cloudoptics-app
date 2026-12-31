"""The "Mark as done" and "Not relevant" links of the weekly review email (PRD v2 REV AC4,
ADR-038 §5).

Mail scanners open links before people do: Microsoft Defender for Office 365 Safe Links checks
each URL when the message arrives and again at the click (Microsoft Learn, "Safe Links in
Microsoft Defender for Office 365", read 30 Dec 2026), and RFC 8058 §1 notes that anti-spam
software "often fetches all resources in mail header fields automatically, without any action
by the user", which is why one-click senders put a confirmation step behind a plain link. So
opening a link changes nothing: it opens a page in the app (``/review/act``) that asks, and only
its button changes the recommendation, with a POST.

The link's secret is in the URL's fragment (``#...``), which browsers never send to a server,
so no access log, proxy or referrer carries it; the page sends it in a POST body. It is 64
random-looking bytes, base64url without padding (86 characters): the workspace id (16 bytes),
the link's id (16) and 32 random bytes, of which only a SHA-256 is stored (as the connect
invites, ADR-022). The stored row says whose link it is, which recommendation and which action,
and until when (``LINK_DAYS``). It is refused, saying only "This link does not work", when it is
unknown, altered, for another workspace, or its person is no longer an admin or member there;
and in a workspace that requires multi-factor sign-in, where a link cannot ask for it. It works
once (``used_at``); after the recommendation changed in any way since the email (marked from
the other link, by someone else, or in the app) it changes nothing. It never signs anyone in:
the answer is the page's words, nothing else.

The change is the app's own (``recommendations.routes._apply``): the recommendation's history
and the audit log record it as the link's person, with the reason "from the weekly review
email". Nothing here logs a token or an email address.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import date
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.platform.db import scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.recommendations.queries import OPEN
from cloudoptics.reporting import review_words as words

Action = Literal["done", "not_relevant"]
LinkState = Literal["ready", "done", "not_relevant", "used", "expired", "changed", "refused"]

#: How long a link works; the link page's words say it from here (ADR-038 §5).
LINK_DAYS = 7
#: How long a link row is kept after it expires, so the link still says "expired" rather than
#: "does not work"; then the daily ``review_link.expire`` job deletes it (about 37 days in all).
KEPT_DAYS = 30
SECRET_BYTES = 32
TOKEN_LENGTH = 86
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{86}")
HASH_PREFIX = b"cloudoptics/review-link:"
#: The recommendation's status each action sets (the existing statuses; ADR-038 §4).
STATUS: dict[Action, Literal["done", "dismissed"]] = {"done": "done", "not_relevant": "dismissed"}

# Literal statements only; values are always bound parameters.
NEW_LINK = text(
    "INSERT INTO review_link (id, tenant_id, user_id, recommendation_id, action, week_start, "
    "secret_hash, expires_at) VALUES (:id, :t, :u, :r, :a, :w, :h, "
    "now() + make_interval(days => :days))"
)
FIND = text(
    "SELECT id, user_id, recommendation_id, action, secret_hash, created_at, used_at, "
    "expires_at <= now() AS expired FROM review_link WHERE id = :id"
)
FIND_FOR_UPDATE = text(
    "SELECT id, user_id, recommendation_id, action, secret_hash, created_at, used_at, "
    "expires_at <= now() AS expired FROM review_link WHERE id = :id FOR UPDATE"
)
MEMBER = text(
    "SELECT m.role, t.mfa_required, t.name FROM membership m JOIN tenant t ON t.id = m.tenant_id "
    "WHERE m.tenant_id = :t AND m.user_id = :u"
)
RECOMMENDATION = text("SELECT title, status FROM recommendation WHERE id = :r")
RECOMMENDATION_FOR_UPDATE = text(
    "SELECT title, status FROM recommendation WHERE id = :r FOR UPDATE"
)
# Any status change since the link was made: the email no longer says what is true.
MOVED = text(
    "SELECT EXISTS (SELECT 1 FROM recommendation_event WHERE recommendation_id = :r "
    "AND kind = 'status_changed' AND created_at > :since)"
)
USED = text("UPDATE review_link SET used_at = now() WHERE id = :id AND used_at IS NULL")
# Across workspaces (``scheduler_scope``): the policy lets the job see and delete only expired
# links (migration 0094).
EXPIRE = text("DELETE FROM review_link WHERE expires_at < now() - make_interval(days => :days)")


def _hash(secret: bytes) -> bytes:
    return hashlib.sha256(HASH_PREFIX + secret).digest()


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_token(tenant_id: uuid.UUID, link_id: uuid.UUID, secret: bytes) -> str:
    return _encode(tenant_id.bytes + link_id.bytes + secret)


@dataclass(frozen=True)
class Parts:
    tenant_id: uuid.UUID
    link_id: uuid.UUID
    secret: bytes


def parse(token: object) -> Parts | None:
    """The token's parts, or None for anything that is not exactly a token this module made
    (another length or alphabet, or a second spelling of the same bytes)."""
    if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "==")
    except (binascii.Error, ValueError):
        return None
    if len(raw) != 32 + SECRET_BYTES or _encode(raw) != token:
        return None
    return Parts(uuid.UUID(bytes=raw[:16]), uuid.UUID(bytes=raw[16:32]), raw[32:])


async def new_link(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    recommendation_id: uuid.UUID,
    action: Action,
    week_start: date,
) -> str:
    """A new link's token, for one person, one recommendation and one action. Inside the
    workspace's scope; the row is written with the email's transaction."""
    link_id = uuid7()
    secret = secrets.token_bytes(SECRET_BYTES)
    await session.execute(
        NEW_LINK,
        {
            "id": link_id,
            "t": tenant_id,
            "u": user_id,
            "r": recommendation_id,
            "a": action,
            "w": week_start,
            "h": _hash(secret),
            "days": LINK_DAYS,
        },
    )
    return make_token(tenant_id, link_id, secret)


def url(app_url: str, token: str) -> str:
    """The link in the email: the app's confirmation page, the secret in the fragment."""
    return f"{app_url.rstrip('/')}/review/act#{token}"


@dataclass(frozen=True)
class Page:
    """What the link's page shows."""

    state: LinkState
    heading: str
    message: str
    #: The button's words while the link can still be used.
    button: str | None = None


def page(
    state: LinkState, *, title: str = "", workspace: str = "", action: Action = "done"
) -> Page:
    heading, message = words.LINK_PAGE[state]
    values = {
        "question": words.QUESTION[action],
        "title": title,
        "workspace": workspace,
        "verify": words.VERIFY,
        "days": LINK_DAYS,
    }
    return Page(
        state,
        heading.format(**values),
        message.format(**values),
        words.BUTTON[action] if state == "ready" else None,
    )


REFUSED = page("refused")


@dataclass(frozen=True)
class Found:
    parts: Parts
    link: Any
    title: str
    workspace: str
    action: Action


async def _find(session: AsyncSession, token: object, *, lock: bool) -> Found | Page:
    """The link the token names and its state, in the token's workspace scope; a ``Page`` when
    it cannot be used. ``lock``: hold the link and its recommendation until the commit, so two
    uses at once take turns and the second sees the first."""
    parts = parse(token)
    if parts is None:
        return REFUSED
    await scope(session, tenant_id=parts.tenant_id)
    link = (await session.execute(FIND_FOR_UPDATE if lock else FIND, {"id": parts.link_id})).first()
    # A link of another workspace is invisible here (RLS), so it is None too.
    if link is None or not hmac.compare_digest(bytes(link.secret_hash), _hash(parts.secret)):
        return REFUSED
    member = (
        await session.execute(MEMBER, {"t": parts.tenant_id, "u": link.user_id})
    ).one_or_none()
    if member is None or member.role not in ("admin", "member") or member.mfa_required:
        return REFUSED
    action: Action = "not_relevant" if link.action == "not_relevant" else "done"
    if link.used_at is not None:
        return page("used", action=action)
    if link.expired:
        return page("expired", action=action)
    query = RECOMMENDATION_FOR_UPDATE if lock else RECOMMENDATION
    rec = (await session.execute(query, {"r": link.recommendation_id})).one_or_none()
    if rec is None:
        return REFUSED
    moved = (
        await session.execute(MOVED, {"r": link.recommendation_id, "since": link.created_at})
    ).scalar_one()
    if rec.status not in OPEN or moved:
        return page("changed", title=rec.title, workspace=member.name, action=action)
    return Found(parts, link, rec.title, member.name, action)


async def check(session: AsyncSession, token: object) -> Page:
    """What the page shows when it opens: reads only."""
    found = await _find(session, token, lock=False)
    if isinstance(found, Page):
        return found
    return page("ready", title=found.title, workspace=found.workspace, action=found.action)


async def use(session: AsyncSession, request: Request, token: object) -> Page:
    """The page's button: make the change, once, as the link's person."""
    found = await _find(session, token, lock=True)
    if isinstance(found, Page):
        return found
    link = found.link
    await scope(session, tenant_id=found.parts.tenant_id, user_id=link.user_id)
    await mark(
        session, request, found.parts.tenant_id, link.user_id, link.recommendation_id,
        found.action, "email",
    )  # fmt: skip
    await session.execute(USED, {"id": link.id})
    return page(found.action, title=found.title, workspace=found.workspace, action=found.action)


async def expire(session: AsyncSession) -> int:
    """Delete the links ``KEPT_DAYS`` past their expiry, in every workspace. Inside a
    ``scheduler_scope`` transaction; whether or not the review is on."""
    result = await session.execute(EXPIRE, {"days": KEPT_DAYS})
    return int(getattr(result, "rowcount", 0) or 0)


async def mark(
    session: AsyncSession,
    request: Request,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    recommendation_id: uuid.UUID,
    action: Action,
    where: Literal["email", "app"],
) -> bool:
    """Done or not relevant, through the app's own change (history, audit row as the person).
    False when the recommendation is gone."""
    # Imported here: the recommendations routes import much of the app.
    from cloudoptics.recommendations.routes import RecommendationChange, _apply

    change = RecommendationChange(status=STATUS[action], reason=words.REASON[(action, where)])
    access = SimpleNamespace(tenant_id=tenant_id, user=SimpleNamespace(id=user_id))
    return await _apply(session, request, access, recommendation_id, change)
