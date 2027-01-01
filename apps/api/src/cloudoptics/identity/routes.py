"""/v1/me, /v1/tenants and members (docs/09 §3.2 "Auth & session", "Tenants")."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal, Self
from zoneinfo import available_timezones

from fastapi import APIRouter, Depends, Request, status
from pydantic import EmailStr, Field, field_validator, model_validator
from sqlalchemy import text

from cloudoptics.analytics import funnel
from cloudoptics.audit import log as audit
from cloudoptics.identity.deps import (
    AdminAccess,
    Role,
    Session,
    User,
    ViewerAccess,
    has_mfa,
    is_platform_admin,
)
from cloudoptics.identity.invites import accept_invites
from cloudoptics.platform.api import ApiModel, ApiProblem, user_actor
from cloudoptics.platform.db import scope
from cloudoptics.platform.head import is_head
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.ratelimit import per_ip
from cloudoptics.platform.settings import get_settings
from cloudoptics.support import service as support

router = APIRouter(prefix="/v1", tags=["identity"])

# PRD v2 CUR AC1: the currencies of the header switch, saved per person (AC3).
ViewCurrency = Literal["USD", "NGN", "GBP"]

# Defaults when a workspace is created; admins can change them (PRD Epic E3). Each country's
# currency is one a workspace may say its cloud bills are paid in (PRD v2 CUR AC9); the
# default is NGN for a Nigerian workspace and USD for any other (FXT AC1, ``paid_in_default``).
COUNTRY_DEFAULTS: dict[str, tuple[str, str]] = {
    "NG": ("NGN", "Africa/Lagos"),
    "KE": ("KES", "Africa/Nairobi"),
    "GH": ("GHS", "Africa/Accra"),
    "ZA": ("ZAR", "Africa/Johannesburg"),
    "EG": ("EGP", "Africa/Cairo"),
    "RW": ("RWF", "Africa/Kigali"),
    "UG": ("UGX", "Africa/Kampala"),
    "TZ": ("TZS", "Africa/Dar_es_Salaam"),
    "GB": ("GBP", "Europe/London"),
}
SUPPORTED_CURRENCIES = {c for c, _ in COUNTRY_DEFAULTS.values()} | {"USD", "EUR"}
#: The rate bases a person can read the paid-in currency at, once a rate paid exists (FXT AC3).
FxBasis = Literal["paid", "official", "market"]


def paid_in_default(country_code: str) -> str:
    """The currency a new workspace's bills are paid in, until an admin changes it: NGN in
    Nigeria, USD anywhere else (FXT AC1)."""
    return "NGN" if country_code == "NG" else "USD"


# The team day rate (S5b plan Task 20, X11): an amount and its currency, set together or not at
# all (no default, Q11). It is used only to show payback on deployment advice.
DayRateCurrency = Literal["USD", "NGN", "GBP"]
DAY_RATE_FIELDS = frozenset({"engineer_day_cost", "engineer_day_currency"})
DAY_RATE_TOGETHER = "Give the day rate's amount and currency together, or null for both."
CENT = Decimal("0.01")


def _text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


class SupportSession(ApiModel):
    """A staff member's active break-glass grant (read-only, until ``expiresAt``)."""

    grant_id: uuid.UUID
    expires_at: datetime


class Membership(ApiModel):
    tenant_id: uuid.UUID
    tenant_name: str
    role: Role
    # Set for a workspace a Cloudoptics staff member reads under break-glass (role viewer).
    support: SupportSession | None = None


class Me(ApiModel):
    id: uuid.UUID
    email: EmailStr
    display_name: str | None
    #: The person's currency for every amount (CUR AC3): saved on the server, USD at first.
    currency: ViewCurrency
    #: The rate basis the person picked for the currency the bills are paid in (FXT AC3);
    #: null means the default (the rate paid once entered).
    fx_basis: FxBasis | None = None
    memberships: list[Membership]
    # Cloudoptics staff (platform admins): the web app shows the support access tool.
    staff: bool = False


class MePatch(ApiModel):
    """Either or both: the person's currency (CUR AC3) and rate basis (FXT AC3; null goes
    back to the default)."""

    currency: ViewCurrency | None = None
    fx_basis: FxBasis | None = None

    @model_validator(mode="after")
    def _something(self) -> MePatch:
        if not self.model_fields_set & {"currency", "fx_basis"}:
            raise ValueError("give a currency or an fxBasis")
        if "currency" in self.model_fields_set and self.currency is None:
            raise ValueError("currency cannot be null")
        return self


def _check_timezone(value: str | None) -> str | None:
    if value is not None and value not in available_timezones():
        raise ValueError("unknown IANA time zone")
    return value


def _check_currency(value: str | None) -> str | None:
    if value is not None and value not in SUPPORTED_CURRENCIES:
        raise ValueError(f"currency must be one of {sorted(SUPPORTED_CURRENCIES)}")
    return value


class TenantCreate(ApiModel):
    name: str = Field(min_length=1, max_length=120)
    country_code: str = Field(pattern=r"^[A-Z]{2}$")
    paid_in_currency: str | None = None
    time_zone: str | None = None
    # First-touch campaign from the sign-in link (SITE-15), sent once by the app.
    attribution: funnel.Attribution | None = None

    _tz = field_validator("time_zone")(_check_timezone)
    _ccy = field_validator("paid_in_currency")(_check_currency)


class TenantPatch(ApiModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    paid_in_currency: str | None = None
    time_zone: str | None = None
    mfa_required: bool | None = None
    engineer_day_cost: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    engineer_day_currency: DayRateCurrency | None = None
    # The report's wording by Claude (plan Task 26, X2): on for the workspace unless its admin
    # turns it off, and real resource names only when the admin allows them (they are put back
    # after validation; Claude never sees them).
    narrative_enabled: bool | None = None
    narrative_real_names: bool | None = None

    _tz = field_validator("time_zone")(_check_timezone)
    _ccy = field_validator("paid_in_currency")(_check_currency)

    @model_validator(mode="after")
    def _day_rate_together(self) -> Self:
        sent = DAY_RATE_FIELDS & self.model_fields_set
        if sent and (
            sent != DAY_RATE_FIELDS
            or (self.engineer_day_cost is None) != (self.engineer_day_currency is None)
        ):
            raise ValueError(DAY_RATE_TOGETHER)
        return self


class Tenant(ApiModel):
    id: uuid.UUID
    name: str
    country_code: str
    #: The currency the workspace's cloud bills are paid in (CUR AC9, FXT AC1). Amounts are
    #: shown in each person's own currency (``/v1/me``), not this one.
    paid_in_currency: str
    time_zone: str
    mfa_required: bool
    status: str
    created_at: datetime
    role: Role
    # S5b deployment advice is on for this workspace (the flag is on and it is listed). The web
    # shows nothing of S5b without it.
    deploy_advice: bool = False
    # The team day rate (X11); both None when none is set.
    engineer_day_cost: Decimal | None = None
    engineer_day_currency: str | None = None
    # The report's wording settings (Task 26); both off until the admin turns them on (0072).
    narrative_enabled: bool = False
    narrative_real_names: bool = False
    # The budget guardrail check is on for this deployment (PRD v2 GRD, ADR-026): the Overview
    # asks for it, and shows anything of it, only when this is true.
    guardrail_check: bool = Field(default_factory=lambda: get_settings().guardrail_check)
    # The data-location map and region planner are on for this deployment (PRD v2 LOC AC1,
    # ADR-035): the web shows their page and link only when this is true.
    data_location: bool = Field(default_factory=lambda: get_settings().data_location)
    # Jira issues from recommendations are on for this deployment (PRD v2 4b-JIRA, ADR-033):
    # the web app shows the Jira settings and the "Create Jira issue" action only then.
    jira_issues: bool = Field(default_factory=lambda: get_settings().jira_issues)
    # The founder weekly review replaces the weekly digest for this deployment (PRD v2 REV,
    # ADR-038): the web shows its page and link only when this is true.
    weekly_review: bool = Field(default_factory=lambda: get_settings().weekly_review)
    # Plans and billing are on for this deployment (PRD v2 4a, ADR-032): Settings shows the
    # billing page to admins only when this is true.
    billing: bool = Field(default_factory=lambda: get_settings().billing_enabled)


class Member(ApiModel):
    user_id: uuid.UUID
    email: str
    display_name: str | None
    role: Role
    joined_at: datetime


# Literal statements only; request values are always bound parameters.
SELECT_TENANT = text(
    "SELECT id, name, country_code, paid_in_currency, time_zone, mfa_required, status, "
    "created_at, engineer_day_cost, engineer_day_currency, narrative_enabled, "
    "narrative_real_names FROM tenant WHERE id = :t"
)
# ``display_currency`` is written too, for the previous release during a deploy (0075: expand
# only; the contract step drops it).
INSERT_TENANT = text(
    "INSERT INTO tenant (id, name, country_code, paid_in_currency, display_currency, time_zone) "
    "VALUES (:id, :name, :cc, :ccy, :ccy, :tz) RETURNING id, name, country_code, "
    "paid_in_currency, time_zone, mfa_required, status, created_at"
)
UPDATE_TENANT = text(
    "UPDATE tenant SET name = COALESCE(:name, name), "
    "paid_in_currency = COALESCE(:paid_in_currency, paid_in_currency), "
    "display_currency = COALESCE(:paid_in_currency, display_currency), "
    "time_zone = COALESCE(:time_zone, time_zone), "
    "mfa_required = COALESCE(:mfa_required, mfa_required), "
    "narrative_enabled = COALESCE(:narrative_enabled, narrative_enabled), "
    "narrative_real_names = COALESCE(:narrative_real_names, narrative_real_names) WHERE id = :t"
)
SET_DAY_RATE = text(
    "UPDATE tenant SET engineer_day_cost = :cost, engineer_day_currency = :ccy WHERE id = :t"
)


class AuthConfig(ApiModel):
    mode: Literal["dev", "oidc"]
    configured: bool
    provider: Literal["workos", "oidc"] | None = None
    issuer: str | None = None
    client_id: str | None = None


@router.get(
    "/auth/config",
    response_model=AuthConfig,
    response_model_by_alias=True,
    dependencies=[Depends(per_ip("public", lambda: get_settings().rate_limit_public_per_minute))],
)
async def auth_config() -> AuthConfig:
    """Public: tells the web app which sign-in to show (no secrets)."""
    settings = get_settings()
    if settings.auth_mode == "dev":
        return AuthConfig(mode="dev", configured=True)
    if settings.workos_client_id:
        return AuthConfig(
            mode="oidc", configured=True, provider="workos", client_id=settings.workos_client_id
        )
    return AuthConfig(
        mode="oidc",
        configured=settings.oidc_configured,
        issuer=settings.oidc_issuer or None,
        client_id=settings.oidc_audience or None,
    )


@router.get("/me", response_model=Me, response_model_by_alias=True)
async def get_me(request: Request, user: User, session: Session) -> Me:
    """Who is signed in and their workspaces. A GET first accepts the invites waiting for their
    email; a HEAD leaves them waiting for the next GET (``platform/head.py``)."""
    if not is_head(request, changes_body=True):
        await accept_invites(request, user, session)
    return await _me(user, session)


SELECT_CURRENCY = text("SELECT currency, fx_basis FROM app_user WHERE id = :u")
SET_CURRENCY = text("UPDATE app_user SET currency = :c WHERE id = :u")
SET_FX_BASIS = text("UPDATE app_user SET fx_basis = :b WHERE id = :u")


async def _me(user: User, session: Session) -> Me:
    choice = (await session.execute(SELECT_CURRENCY, {"u": user.id})).one()
    rows = await session.execute(
        text(
            "SELECT m.tenant_id, t.name AS tenant_name, m.role FROM membership m "
            "JOIN tenant t ON t.id = m.tenant_id WHERE m.user_id = :u ORDER BY t.name"
        ),
        {"u": user.id},
    )
    memberships = [Membership.model_validate(r._mapping) for r in rows]
    staff = is_platform_admin(user)
    if staff:
        for g in await session.execute(support.OWN_ACTIVE_GRANTS, {"u": user.id}):
            memberships.append(
                Membership(
                    tenant_id=g.tenant_id,
                    tenant_name=g.tenant_name,
                    role="viewer",
                    support=SupportSession(grant_id=g.id, expires_at=g.expires_at),
                )
            )
    return Me(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        currency=str(choice.currency).strip(),
        fx_basis=choice.fx_basis,
        memberships=memberships,
        staff=staff,
    )


@router.patch("/me", response_model=Me, response_model_by_alias=True)
async def patch_me(body: MePatch, user: User, session: Session) -> Me:
    """Save the person's currency (CUR AC3) and rate basis (FXT AC3). Row-level security
    and column grants (0041, 0075, 0076) let the app change only these columns of the
    caller's own row."""
    if body.currency is not None:
        await session.execute(SET_CURRENCY, {"c": body.currency, "u": user.id})
    if "fx_basis" in body.model_fields_set:
        await session.execute(SET_FX_BASIS, {"b": body.fx_basis, "u": user.id})
    return await _me(user, session)


def _not_tracked(request: Request) -> bool:
    return request.headers.get("dnt") == "1" or request.headers.get("sec-gpc") == "1"


@router.post(
    "/tenants",
    response_model=Tenant,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
)
async def create_tenant(
    body: TenantCreate, request: Request, user: User, session: Session
) -> Tenant:
    _, tz = COUNTRY_DEFAULTS.get(body.country_code, ("USD", "UTC"))
    tenant_id = uuid7()
    await scope(session, user_id=user.id, tenant_id=tenant_id)
    row = (
        await session.execute(
            INSERT_TENANT,
            {
                "id": tenant_id,
                "name": body.name.strip(),
                "cc": body.country_code,
                "ccy": body.paid_in_currency or paid_in_default(body.country_code),
                "tz": body.time_zone or tz,
            },
        )
    ).one()
    await session.execute(
        text("INSERT INTO membership (tenant_id, user_id, role) VALUES (:t, :u, 'admin')"),
        {"t": tenant_id, "u": user.id},
    )
    await funnel.emit(
        session,
        "workspace_created",
        tenant_id=tenant_id,
        user_id=user.id,
        # Not kept when the browser asks not to be tracked (Do Not Track, Global Privacy Control).
        attribution=None if _not_tracked(request) else body.attribution,
    )
    await audit.record(
        session,
        tenant_id=tenant_id,
        actor=user_actor(request, user.id),
        action="tenant.created",
        target_type="tenant",
        target_id=str(tenant_id),
        after={
            "name": row.name,
            "countryCode": row.country_code,
            "paidInCurrency": row.paid_in_currency,
        },
    )
    return Tenant(**row._mapping, role="admin", deploy_advice=get_settings().deploy_enabled(row.id))


@router.get("/tenants/{tenant_id}", response_model=Tenant, response_model_by_alias=True)
async def get_tenant(access: ViewerAccess, session: Session) -> Tenant:
    row = (await session.execute(SELECT_TENANT, {"t": access.tenant_id})).one()
    return Tenant(
        **row._mapping, role=access.role, deploy_advice=get_settings().deploy_enabled(row.id)
    )


@router.patch("/tenants/{tenant_id}", response_model=Tenant, response_model_by_alias=True)
async def patch_tenant(
    body: TenantPatch, request: Request, access: AdminAccess, session: Session
) -> Tenant:
    changes = body.model_dump(exclude_none=True, exclude=set(DAY_RATE_FIELDS))
    day_rate = body.model_fields_set >= DAY_RATE_FIELDS
    # An admin without MFA who turned the policy on would lock themselves out at once.
    if body.mfa_required and not await has_mfa(access.user):
        raise ApiProblem(
            status.HTTP_409_CONFLICT,
            "mfa_not_enabled",
            "Turn on multi-factor authentication for your own account and sign in again "
            "before requiring it for this workspace.",
        )
    before = (await session.execute(SELECT_TENANT, {"t": access.tenant_id})).one()
    old = {k: getattr(before, k) for k in changes}
    if changes:
        await session.execute(
            UPDATE_TENANT,
            {
                **body.model_dump(include=set(TenantPatch.model_fields) - DAY_RATE_FIELDS),
                "t": access.tenant_id,
            },
        )
    if day_rate:
        await session.execute(
            SET_DAY_RATE,
            {
                "cost": body.engineer_day_cost,
                "ccy": body.engineer_day_currency,
                "t": access.tenant_id,
            },
        )
        cost = body.engineer_day_cost
        old["engineer_day_cost"] = _text(before.engineer_day_cost)
        old["engineer_day_currency"] = before.engineer_day_currency
        changes["engineer_day_cost"] = _text(None if cost is None else cost.quantize(CENT))
        changes["engineer_day_currency"] = body.engineer_day_currency
    if changes:
        await audit.record(
            session,
            tenant_id=access.tenant_id,
            actor=user_actor(request, access.user.id),
            action="tenant.updated",
            target_type="tenant",
            target_id=str(access.tenant_id),
            before=old,
            after=changes,
        )
    return await get_tenant(access, session)


@router.get(
    "/tenants/{tenant_id}/members", response_model=list[Member], response_model_by_alias=True
)
async def list_members(access: ViewerAccess, session: Session) -> list[Member]:
    rows = await session.execute(
        text(
            "SELECT u.id AS user_id, u.email, u.display_name, m.role, m.created_at AS joined_at "
            "FROM membership m JOIN app_user u ON u.id = m.user_id "
            "WHERE m.tenant_id = :t ORDER BY m.created_at"
        ),
        {"t": access.tenant_id},
    )
    return [Member.model_validate(r._mapping) for r in rows]
