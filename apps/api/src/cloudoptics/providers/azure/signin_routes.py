"""/v1/tenants/{t}/providers/azure/signin: "Connect Azure" by signing in (ADR-020).

    GET  ''          whether the button shows, and the Deploy to Azure link
    POST /start      a one-time Microsoft sign-in link (10 minutes, this admin and workspace)
    POST /callback   {code, state}: trade the code, list what the user can pick
    POST /plan       {session, scopeType, subscriptionId, billingAccountId?}: what will be made
    POST /apply      {session}: make it (single use), then the connection exists
    POST /progress   {session}: the apply's steps so far, for the live view

The token never appears in a request or response: the browser holds only the random session
handle. Everything here is for admins.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Request, status
from pydantic import Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from cloudoptics.audit import log as audit
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.identity.deps import AdminAccess, Session
from cloudoptics.platform.api import ApiModel, ApiProblem, user_actor
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers.azure import connection as azconn
from cloudoptics.providers.azure import routes as azroutes
from cloudoptics.providers.azure import signin

router = APIRouter(prefix="/v1/tenants/{tenant_id}/providers/azure/signin", tags=["connections"])

HANDLE = r"^[A-Za-z0-9_-]{20,128}$"
TAKEN = text("SELECT connection_account_taken('azure', :acct)")
SAVE_LOG = text(
    "UPDATE azure_connection SET setup_log = CAST(:log AS jsonb) WHERE connection_id = :c"
)
TAKEN_MESSAGE = (
    "This Azure subscription or billing account is already connected to another Cloudoptics "
    "workspace. Disconnect it there first, or ask that workspace's admin to invite you."
)


class SignInConfig(ApiModel):
    #: False until the app's client ID and certificate are set: only the manual path shows.
    enabled: bool
    deploy_url: str
    template_url: str


class SignInStart(ApiModel):
    authorize_url: str


class SignInCallback(ApiModel):
    code: str = Field(min_length=1, max_length=4096, pattern=r"^[A-Za-z0-9._~*-]+$")
    state: str = Field(min_length=20, max_length=128, pattern=HANDLE)


class Subscription(ApiModel):
    id: str
    name: str
    state: str


class BillingAccount(ApiModel):
    id: str
    name: str
    agreement: str
    supported: bool


class SignInScopes(ApiModel):
    session: str
    directory_id: str
    subscriptions: list[Subscription]
    billing_accounts: list[BillingAccount]


class SessionBody(ApiModel):
    session: str = Field(min_length=20, max_length=128, pattern=HANDLE)


class PlanBody(SessionBody):
    scope_type: azconn.ScopeType = "subscription"
    subscription_id: str = Field(pattern=azroutes.GUID)
    billing_account_id: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=r"^[0-9A-Za-z:_.-]+$"
    )

    @model_validator(mode="after")
    def _billing(self) -> PlanBody:
        if self.scope_type == "billing_account" and not self.billing_account_id:
            raise ValueError("Pick the billing account.")
        return self


class PlanStep(ApiModel):
    id: str
    label: str
    target: str


class SignInPlan(ApiModel):
    scope: str
    scope_type: azconn.ScopeType
    subscription_id: str
    billing_account_id: str | None
    location: str
    principal_id: str
    resource_group: str
    storage_account: str
    container: str
    export_name: str
    steps: list[PlanStep]
    #: Owner, or Contributor plus User Access Administrator (or RBAC Administrator).
    needs: str
    deploy_url: str


class StepResult(ApiModel):
    id: str
    label: str
    target: str
    status: Literal["pending", "running", "done", "failed"]
    result: str | None = None
    at: str | None = None


class SignInApplied(ApiModel):
    status: Literal["done", "failed"]
    code: str | None = None
    message: str | None = None
    steps: list[StepResult]
    connection: azroutes.AzureConnection | None = None


class SignInProgress(ApiModel):
    steps: list[StepResult]


def _not_configured() -> ApiProblem:
    return ApiProblem(
        status.HTTP_404_NOT_FOUND,
        "signin_not_configured",
        "Signing in with Microsoft is not set up here. Set it up yourself instead.",
    )


def _problem(exc: signin.SignInError) -> ApiProblem:
    return ApiProblem(exc.status, exc.code, exc.message)


def _session_gone() -> ApiProblem:
    return ApiProblem(
        status.HTTP_400_BAD_REQUEST,
        "signin_session",
        "This sign-in has ended or was already used. Click Connect Azure and sign in again.",
    )


NEEDS = (
    "Sign in as an Owner of the subscription, or a Contributor who is also User Access "
    "Administrator or Role Based Access Control Administrator."
)


@router.get("", response_model=SignInConfig)
async def config(access: AdminAccess) -> SignInConfig:
    return SignInConfig(
        enabled=signin.enabled(),
        deploy_url=signin.deploy_url(),
        template_url=get_settings().azure_template_url,
    )


@router.post("/start", response_model=SignInStart, status_code=status.HTTP_201_CREATED)
async def start(access: AdminAccess, session: Session) -> SignInStart:
    if not signin.enabled():
        raise _not_configured()
    return SignInStart(authorize_url=await signin.start(session, access.tenant_id, access.user.id))


@router.post("/callback", response_model=SignInScopes, status_code=status.HTTP_201_CREATED)
async def callback(body: SignInCallback, access: AdminAccess) -> SignInScopes:
    """Microsoft sent the browser back: check the state, trade the code, list the scopes."""
    if not signin.enabled():
        raise _not_configured()
    try:
        verifier = await signin.consume_state(access.tenant_id, access.user.id, body.state)
    except signin.StateRefusedError:
        raise ApiProblem(
            status.HTTP_400_BAD_REQUEST,
            "signin_state",
            "This sign-in has expired or was already used. Click Connect Azure again.",
        ) from None
    try:
        token = await signin.exchange(body.code, verifier)
        scopes = await signin.list_scopes(signin.UserApi(token))
    except signin.SignInError as exc:
        raise _problem(exc) from None
    if not scopes.subscriptions:
        raise ApiProblem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "signin_no_subscriptions",
            "Your sign-in can't see any subscription in this directory. Sign in with an account "
            "that has a role on the subscription.",
        )
    handle = await signin.open_session(access.tenant_id, access.user.id, token)
    return SignInScopes(
        session=handle,
        directory_id=token.directory_id,
        subscriptions=[Subscription(**s) for s in scopes.subscriptions],
        billing_accounts=[
            BillingAccount(
                id=b["id"],
                name=b["name"],
                agreement=b["agreement"],
                supported=b["supported"] == "yes",
            )
            for b in scopes.billing_accounts
        ],
    )


async def _taken(session: Session, account: str) -> bool:
    return bool((await session.execute(TAKEN, {"acct": account})).scalar_one())


@router.post("/plan", response_model=SignInPlan)
async def plan(body: PlanBody, access: AdminAccess, session: Session) -> SignInPlan:
    """Exactly what Apply will create. Nothing changes in Azure yet."""
    try:
        row_id, token = await signin.read_session(access.tenant_id, access.user.id, body.session)
    except signin.SessionRefusedError:
        raise _session_gone() from None
    location = get_settings().azure_signin_location
    try:
        made = await signin.make_plan(
            signin.UserApi(token),
            access.tenant_id,
            scope_type=body.scope_type,
            subscription_id=body.subscription_id,
            billing_account_id=body.billing_account_id,
            location=location,
        )
    except signin.SignInError as exc:
        raise _problem(exc) from None
    if await _taken(session, made.account_id):
        raise ApiProblem(status.HTTP_409_CONFLICT, "account_in_use", TAKEN_MESSAGE)
    await signin.save_plan(access.tenant_id, row_id, made)
    return SignInPlan(
        scope=made.scope,
        scope_type=made.scope_type,
        subscription_id=made.subscription_id,
        billing_account_id=made.billing_account_id,
        location=made.location,
        principal_id=made.principal_id,
        resource_group=made.resource_group,
        storage_account=made.storage_account,
        container=made.container,
        export_name=made.export,
        steps=[PlanStep(**s) for s in made.steps()],
        needs=NEEDS,
        deploy_url=signin.deploy_url(),
    )


async def _existing_code(session: Session, tenant_id: uuid.UUID, account: str) -> str | None:
    row = (await session.execute(azroutes.EXISTING, {"acct": account})).one_or_none()
    if row is None or row.status == "disconnected":
        return None
    detail = await azconn.load(session, row.id)
    if detail is None or detail.external_id_enc is None:
        return None
    return get_encryptor().decrypt(bytes(detail.external_id_enc), tenant_id)


async def _save(
    request: Request,
    access: AdminAccess,
    session: Session,
    made: signin.Plan,
    directory_id: str,
    code: str,
    log: list[dict[str, Any]],
) -> azroutes.AzureConnection:
    """The connection, as the manual path makes it, pointing at what the sign-in created."""
    account = made.account_id
    params = {
        "t": access.tenant_id,
        "acct": account,
        "type": "management" if made.scope_type == "billing_account" else "standalone",
        "code": get_encryptor().encrypt(code, access.tenant_id),
        "stack": azconn.STACK_NAME,
        "bucket": f"{made.storage_account}/{made.container}",
        "prefix": made.folder,
        "by": access.user.id,
    }
    existing = (await session.execute(azroutes.EXISTING, {"acct": account})).one_or_none()
    connection_id = existing.id if existing is not None else uuid7()
    try:
        async with session.begin_nested():
            if existing is None:
                await session.execute(azroutes.INSERT_CONNECTION, {**params, "id": connection_id})
            else:
                await session.execute(azroutes.RESET_CONNECTION, {**params, "id": connection_id})
            await session.execute(
                azroutes.UPSERT_DETAIL,
                {
                    "id": connection_id,
                    "t": access.tenant_id,
                    "dir": directory_id,
                    "scope": made.scope_type,
                    "billing": made.billing_account_id,
                    "subs": [made.subscription_id] if made.scope_type == "subscription" else [],
                    "account": made.storage_account,
                    "container": made.container,
                    "path": made.folder,
                },
            )
            await session.execute(SAVE_LOG, {"log": json.dumps(log), "c": connection_id})
    except IntegrityError as exc:
        raise ApiProblem(status.HTTP_409_CONFLICT, "account_in_use", TAKEN_MESSAGE) from exc
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="connection.reconnected" if existing is not None else "connection.created",
        target_type="cloud_connection",
        target_id=str(connection_id),
        after={
            "provider": "azure",
            "accountId": account,
            "scopeType": made.scope_type,
            "method": "sign_in",
            "created": [{"id": e["id"], "status": e["status"]} for e in log],
        },
    )
    return azroutes._model(await azroutes._load(session, connection_id))


@router.post("/apply", response_model=SignInApplied)
async def apply(
    body: SessionBody, request: Request, access: AdminAccess, session: Session
) -> SignInApplied:
    """Create the plan in Azure with the user's sign-in, then the connection. Single use:
    the token leaves the database before the first call and is dropped when this returns."""
    try:
        row_id, token, made = await signin.take_session(
            access.tenant_id, access.user.id, body.session
        )
    except signin.SessionRefusedError:
        raise _session_gone() from None
    if await _taken(session, made.account_id):
        raise ApiProblem(status.HTTP_409_CONFLICT, "account_in_use", TAKEN_MESSAGE)
    code = await _existing_code(session, access.tenant_id, made.account_id)
    code = code or azconn.new_ownership_code()
    result = await signin.apply(
        signin.UserApi(token), made, code, signin.progress_saver(access.tenant_id, row_id)
    )
    directory_id = token.directory_id
    del token  # Nothing keeps the sign-in past this point.
    steps = [StepResult(**e) for e in result.log]
    if result.error is not None:
        await audit.record(
            session,
            tenant_id=access.tenant_id,
            actor=user_actor(request, access.user.id),
            action="connection.signin_failed",
            target_type="azure_scope",
            target_id=made.account_id,
            after={
                "provider": "azure",
                "code": result.error.code,
                "created": [{"id": e["id"], "status": e["status"]} for e in result.log],
            },
        )
        return SignInApplied(
            status="failed", code=result.error.code, message=result.error.message, steps=steps
        )
    connection = await _save(request, access, session, made, directory_id, code, result.log)
    return SignInApplied(status="done", steps=steps, connection=connection)


@router.post("/progress", response_model=SignInProgress)
async def progress(body: SessionBody, access: AdminAccess) -> SignInProgress:
    entries = await signin.read_progress(access.tenant_id, access.user.id, body.session)
    if entries is None:
        return SignInProgress(steps=[])
    return SignInProgress(steps=[StepResult(**e) for e in entries])
