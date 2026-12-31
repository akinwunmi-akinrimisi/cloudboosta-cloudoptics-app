"""The weekly review in the app (PRD v2 REV AC2, AC4; ADR-038).

- ``GET /v1/tenants/{t}/review``: the latest week's review, the same page as the email, in the
  reader's currency, with the same actions and what happened to each since. Reads only (a
  support session can open it). Not ETagged: it is read once per visit.
- ``POST /v1/tenants/{t}/review/actions/{id}``: Done or Not relevant from the app (members and
  admins), the same change as the email's link. An owner is chosen through the recommendations'
  own PATCH (``assigneeId``).
- ``POST /v1/review-link/check`` and ``/use``: the email link's page (``review_links``), with
  no sign-in; the token is in the body, never in a URL. Both answer 200 with the page's words,
  whatever the token, and are limited per client address like the other public routes.

With ``Settings.weekly_review`` off every route answers 404.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import Field

from cloudoptics.fx import view as fx_view
from cloudoptics.identity.deps import MemberAccess, Session, TenantAccess, ViewerAccess
from cloudoptics.platform import ratelimit
from cloudoptics.platform.api import ApiModel
from cloudoptics.platform.settings import get_settings
from cloudoptics.recommendations.queries import OPEN
from cloudoptics.reporting import review, review_links
from cloudoptics.reporting import review_words as words


def switched_on() -> None:
    """404 while the setting is off. On the workspace routes it runs after the workspace and
    role checks (as ``integrations.jira.routes`` does), so a stranger, a connect-invite session
    or a support session gets the same answer as on any other route."""
    if not get_settings().weekly_review:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


async def _viewer(access: ViewerAccess) -> TenantAccess:
    switched_on()
    return access


async def _member(access: MemberAccess) -> TenantAccess:
    switched_on()
    return access


ReviewViewer = Annotated[TenantAccess, Depends(_viewer)]
ReviewMember = Annotated[TenantAccess, Depends(_member)]

router = APIRouter(prefix="/v1/tenants/{tenant_id}/review", tags=["reporting"])
link_router = APIRouter(
    prefix="/v1/review-link",
    tags=["reporting"],
    dependencies=[
        Depends(switched_on),
        Depends(
            ratelimit.per_ip("review-link", lambda: get_settings().rate_limit_public_per_minute)
        ),
    ],
)


class ReviewSection(ApiModel):
    title: str
    lines: list[str]
    path: str
    link: str


class ReviewAction(ApiModel):
    id: uuid.UUID
    title: str
    saving: str
    risk: str
    owner: str
    assignee_id: uuid.UUID | None
    steps: list[str]
    console_url: str | None
    state: Literal["open", "done", "not_relevant", "closed"]
    state_text: str | None


class ReviewTerm(ApiModel):
    term: str
    meaning: str


class ReviewView(ApiModel):
    week_start: date
    week_end: date
    heading: str
    intro: str
    sections: list[ReviewSection]
    actions_title: str
    actions_empty: str
    actions: list[ReviewAction]
    words_title: str
    words: list[ReviewTerm]
    footer: str
    #: Admins and members can mark actions and choose owners; viewers read.
    can_act: bool


@router.get("", response_model=ReviewView)
async def read_review(
    access: ReviewViewer, session: Session, today: date | None = None
) -> ReviewView:
    """The last full week's review, as the email says it (in this reader's currency).
    ``today``: the workspace's date to read it as of (default: today in its time zone)."""
    now = datetime.now(UTC)
    built = await review.latest(session, access.tenant_id, now, today)
    if built is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No bills for last week yet")
    view = await fx_view.view_for(session, access.tenant_id, access.user.id)
    wording = await fx_view.wording(
        session,
        access.tenant_id,
        view.currency,
        built.first_day,
        built.week_end,
        today or now.date(),
    )
    w = review.write(built, wording)
    return ReviewView(
        week_start=built.week_start,
        week_end=built.week_end,
        heading=w.heading,
        intro=w.intro,
        sections=[
            ReviewSection(title=s.title, lines=s.lines, path=s.path, link=s.link)
            for s in w.sections
        ],
        actions_title=w.actions_title,
        actions_empty=words.ACTIONS_NONE,
        actions=[
            ReviewAction(
                id=a.id,
                title=a.title,
                saving=a.saving,
                risk=a.risk,
                owner=a.owner,
                assignee_id=a.assignee_id,
                steps=a.steps,
                console_url=a.console_url,
                state=a.state,
                state_text=a.done_text,
            )
            for a in w.actions
        ],
        words_title=words.WORDS_TITLE,
        words=[ReviewTerm(term=t.name, meaning=t.meaning) for t in w.terms],
        footer=w.basis,
        can_act=access.role in ("admin", "member") and access.support_grant_id is None,
    )


class ReviewMark(ApiModel):
    action: Literal["done", "not_relevant"]


@router.post("/actions/{recommendation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def mark_action(
    recommendation_id: uuid.UUID,
    body: ReviewMark,
    request: Request,
    access: ReviewMember,
    session: Session,
) -> None:
    """Done or Not relevant from the review page (AC4): the recommendation's own change, with
    its history and the audit row as this member. 409 once it is no longer open."""
    row = (
        await session.execute(review_links.RECOMMENDATION_FOR_UPDATE, {"r": recommendation_id})
    ).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "recommendation_not_found")
    if row.status not in OPEN:
        raise HTTPException(status.HTTP_409_CONFLICT, "recommendation_not_open")
    await review_links.mark(
        session, request, access.tenant_id, access.user.id, recommendation_id, body.action, "app"
    )


class LinkToken(ApiModel):
    token: str = Field(max_length=200)


class LinkPage(ApiModel):
    state: Literal["ready", "done", "not_relevant", "used", "expired", "changed", "refused"]
    heading: str
    message: str
    button: str | None = None


def _page(p: review_links.Page) -> LinkPage:
    return LinkPage(state=p.state, heading=p.heading, message=p.message, button=p.button)


@link_router.post("/check", response_model=LinkPage)
async def check_link(body: LinkToken, session: Session) -> LinkPage:
    """What the link's page says when it opens. Changes nothing."""
    return _page(await review_links.check(session, body.token))


@link_router.post("/use", response_model=LinkPage)
async def use_link(body: LinkToken, request: Request, session: Session) -> LinkPage:
    """The page's button: the change, once."""
    return _page(await review_links.use(session, request, body.token))
