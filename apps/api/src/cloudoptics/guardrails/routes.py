"""/v1/tenants/{t}/guardrails (PRD v2 GRD AC3 and AC6; ADR-026): the latest guardrail check
per connection, for the Overview. Viewers and above."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter

from cloudoptics.guardrails import aws, service
from cloudoptics.identity.deps import Session, ViewerAccess
from cloudoptics.platform.api import ApiModel
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers.base import ProviderName

router = APIRouter(prefix="/v1/tenants/{tenant_id}/guardrails", tags=["guardrails"])


class GuardrailCheckOut(ApiModel):
    """``status``: ``ok`` (a cost or usage budget with a rising alert that has a subscriber, or
    a budget action), ``missing`` (read in full, none found) or ``couldnt_check`` (``reason``
    says why: ``not_checked_yet`` when there is no check yet, ``stale`` when the last one is
    over two days old). Whether a subscriber's address is verified or its SNS subscription
    confirmed cannot be read, so ``ok`` does not say anyone gets the alert. ``caveats`` are
    notes on the answer. ``lastVerdict`` is the last ``ok`` or ``missing`` from a complete
    read, kept through later failures. ``updateAvailable``: Settings → Connections offers an
    update to this connection's access (required or optional, and what else it changes is said
    there) that would let the check read budget actions."""

    connection_id: uuid.UUID
    provider: ProviderName
    account_id: str | None
    status: Literal["ok", "missing", "couldnt_check"]
    reason: str
    budget_count: int | None
    alerting: bool | None
    has_action: bool | None
    caveats: list[aws.Caveat]
    update_available: bool
    checked_at: datetime | None
    status_since: datetime | None
    last_verdict: Literal["ok", "missing"] | None
    last_verdict_at: datetime | None


class Guardrails(ApiModel):
    enabled: bool
    checks: list[GuardrailCheckOut]


@router.get("", response_model=Guardrails)
async def guardrails(access: ViewerAccess, session: Session) -> Guardrails:
    if not get_settings().guardrail_check:
        return Guardrails(enabled=False, checks=[])
    return Guardrails(
        enabled=True,
        checks=[
            GuardrailCheckOut(
                connection_id=r.connection_id,
                provider=r.provider,
                account_id=r.account_id,
                status=r.status,
                reason=r.reason,
                budget_count=r.budget_count,
                alerting=r.alerting,
                has_action=r.has_action,
                caveats=list(r.caveats),
                update_available=r.update_available,
                checked_at=r.checked_at,
                status_since=r.status_since,
                last_verdict=r.verdict,
                last_verdict_at=r.verdict_at,
            )
            for r in await service.checks(session)
        ],
    )
