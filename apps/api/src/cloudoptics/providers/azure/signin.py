"""Connect Azure by signing in with Microsoft (ADR-020, "Connect Azure").

The customer signs in and approves once; Cloudoptics then creates, with their own delegated
Resource Manager token, what the manual path asks them to build: three read-only role
assignments for our service principal, a resource group, a storage account (HTTPS only, no
public blob access) with a private container, the daily FOCUS export into it, and the
ownership tag. It runs the export once. The token is thrown away; from then on Cloudoptics
reads with its own app-only credential, exactly as for a manually connected subscription.

Microsoft's documented flow (the Sources in ADR-020):

1. ``start``: the browser goes to ``/organizations/oauth2/v2.0/authorize`` with our client ID,
   ``response_type=code``, the registered Web redirect URI, ``scope`` =
   ``https://management.azure.com/user_impersonation`` only (no ``openid``, no
   ``offline_access``: so no ID token and **no refresh token**), ``prompt=consent``, a random
   ``state`` and a PKCE ``S256`` challenge. The first consent creates our service principal in
   the customer's directory. An admin also sees "Consent on behalf of your organization"; it
   is not needed here (this permission is the signed-in user's own access).
2. Microsoft sends the browser back to the web app's callback page with ``code`` and
   ``state`` (or ``error``). The page posts both here with the user's Cloudoptics token.
   ``consume_state`` accepts a state once, only for that user and workspace, within 10 minutes.
3. ``exchange``: ``POST /organizations/oauth2/v2.0/token`` (``grant_type=authorization_code``,
   ``code_verifier``, and our certificate's client assertion instead of a secret).
4. The callback lists the subscriptions and billing accounts the user can see, stores the
   token **encrypted** (tenant-bound AES-GCM) in a 15-minute single-use session row and
   returns a random handle for it. ``plan`` reads the token to say exactly what will be
   created; ``apply`` clears it from the row in its own committed transaction before the
   first change in Azure, holds it in memory for that request only, and drops it. Why a row
   and not process memory: App Platform runs several API instances (ADR-020, "Holding the
   token between requests").

No token is logged, returned, put in an exception, an audit row or a job payload. The access
token's claims are read only for two hints: ``tid`` (the directory) and, on our own app-only
token, ``oid`` (our service principal's object ID there); Azure checks both on every call.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote, urlencode

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers.azure import client as azclient
from cloudoptics.providers.azure import connection as azconn
from cloudoptics.providers.azure.client import API, AzureApi, AzureError
from cloudoptics.providers.azure.credentials import (
    ARM_RESOURCE,
    ASSERTION_TYPE,
    AzureAuthError,
)

log = logging.getLogger(__name__)

SCOPE = "https://management.azure.com/user_impersonation"
AUTHORITY_TENANT = "organizations"
STATE_MINUTES = 10
SESSION_MINUTES = 15
GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
#: Access tokens are JWTs in practice; anything else is refused without being kept.
TOKEN_SHAPE = re.compile(r"[A-Za-z0-9._~+/=-]{20,8192}")
SUPPORTED_AGREEMENTS = {"EnterpriseAgreement", "MicrosoftCustomerAgreement"}

# Built-in role definition IDs (Azure built-in roles reference).
READER = "acdd72a7-3385-48ef-bd42-f606fba81ae7"
COST_MANAGEMENT_READER = "72fafb9e-0641-4937-9268-a91bfd8191a3"
STORAGE_BLOB_DATA_READER = "2a2b9908-6ea1-4ae2-8e65-a410df84e7d1"
# Billing roles (EA service principals; MCA billing roles).
ENROLLMENT_READER = "24f8edb6-1668-4659-b5e2-40bb5f3a7d7e"
MCA_BILLING_ACCOUNT_READER = "50000000-aaaa-bbbb-cccc-100000000002"
ROLE_NAMES = {
    READER: "Reader",
    COST_MANAGEMENT_READER: "Cost Management Reader",
    STORAGE_BLOB_DATA_READER: "Storage Blob Data Reader",
}
#: Role assignment names are GUIDs; ours are derived from scope, role and principal, so a
#: second run PUTs the same assignment (Microsoft's advice for idempotent assignments).
ASSIGNMENT_NAMESPACE = uuid.UUID("6f2d1c1e-5b0a-4e8b-9a43-2f1d3c4b5a69")

RESOURCE_GROUP = "cloudoptics"
CONTAINER = "cloudoptics"
FOLDER = "focus"
EXPORT = "cloudoptics-focus"
FOCUS_VERSION = "1.0r2"
POLL_ATTEMPTS = 30
POLL_WAIT = 2.0

NO_ROLE_RIGHTS = (
    "Your account can't assign roles on this subscription. Ask an Owner, or send this to your "
    "admin."
)
NO_WRITE_RIGHTS = (
    "Your account can't create resources in this subscription. Ask an Owner, or send this to "
    "your admin."
)
NO_EA_RIGHTS = (
    "Your account can't give read access on this enrollment. An Enterprise Administrator can, "
    "or send this to your admin."
)
NO_MCA_RIGHTS = (
    "Your account can't give read access on this billing account. A billing account owner "
    "can, or send this to your admin."
)
SIGN_IN_AGAIN = "Your Microsoft sign-in has ended. Click Connect Azure and sign in again."


class SignInError(Exception):
    """A plain-language refusal for the customer. Never holds a token."""

    def __init__(self, code: str, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class StateRefusedError(Exception):
    """The ``state`` is unknown, used, expired, or another user's or workspace's."""


class SessionRefusedError(Exception):
    """The sign-in handle is unknown, used, expired, or another user's or workspace's."""


@dataclass(frozen=True, repr=False)
class UserToken:
    access: str
    expires_at: datetime
    directory_id: str

    def __repr__(self) -> str:
        return f"<azure.UserToken directory={self.directory_id} expires={self.expires_at:%H:%M}>"


def enabled() -> bool:
    """The button shows only with the app's client ID and certificate configured."""
    return bool(get_settings().azure_client_id) and azclient.assertion_source() is not None


# --- the documented requests ----------------------------------------------------------------


def challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def handle_hash(value: str) -> bytes:
    return hashlib.sha256(b"cloudoptics/azure-signin:" + value.encode()).digest()


def _endpoint(kind: Literal["authorize", "token"]) -> str:
    authority = get_settings().azure_authority_url.rstrip("/")
    return f"{authority}/{AUTHORITY_TENANT}/oauth2/v2.0/{kind}"


def authorize_url(state: str, verifier: str) -> str:
    settings = get_settings()
    params = {
        "client_id": settings.azure_client_id,
        "response_type": "code",
        "redirect_uri": settings.azure_signin_callback_url,
        "response_mode": "query",
        "scope": SCOPE,
        "state": state,
        "prompt": "consent",
        "code_challenge": challenge(verifier),
        "code_challenge_method": "S256",
    }
    return f"{settings.azure_signin_authorize_url or _endpoint('authorize')}?{urlencode(params)}"


def claims(token: str) -> dict[str, Any]:
    """The payload of a JWT access token, unverified. Used only for hints Azure checks
    itself (``tid``, ``oid``); an opaque token gives ``{}``."""
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        data = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _guid_claim(token: str, name: str) -> str | None:
    value = str(claims(token).get(name) or "").lower()
    return value if GUID.fullmatch(value) else None


def _oauth_error(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = {}
    codes = body.get("error_codes") if isinstance(body, dict) else None
    if isinstance(codes, list) and codes:
        return f"AADSTS{codes[0]}"
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, str) and re.fullmatch(r"[a-z_]{1,64}", error):
        return error
    return "server_error" if response.status_code >= 500 else "client_error"


async def exchange(code: str, verifier: str) -> UserToken:
    """Trade the code for a delegated Resource Manager token (certificate client assertion)."""
    settings = get_settings()
    source = azclient.assertion_source()
    if source is None or not settings.azure_client_id:
        raise SignInError("signin_not_configured", "Signing in with Microsoft is not set up.")
    url = _endpoint("token")
    data = {
        "client_id": settings.azure_client_id,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.azure_signin_callback_url,
        "scope": SCOPE,
        "code_verifier": verifier,
        "client_assertion_type": ASSERTION_TYPE,
        "client_assertion": source.assertion(settings.azure_client_id, url),
    }
    try:
        response = await azclient.tokens().http.post(url, data=data)
    except httpx.HTTPError as exc:
        raise SignInError(
            "signin_unavailable", f"Microsoft did not answer ({type(exc).__name__}). Try again."
        ) from None
    if response.status_code != 200:
        reason = _oauth_error(response)
        log.warning("Azure sign-in: the code was refused (%s)", reason)
        raise SignInError(
            "signin_refused",
            "Microsoft did not complete the sign-in. Click Connect Azure and try again.",
        )
    try:
        body = response.json()
    except ValueError:
        body = {}
    access = body.get("access_token") if isinstance(body, dict) else None
    if not (isinstance(access, str) and TOKEN_SHAPE.fullmatch(access)):
        raise SignInError("signin_refused", "Microsoft did not send a usable sign-in.")
    try:
        lifetime = int(body.get("expires_in") or 0)
    except (TypeError, ValueError):
        lifetime = 0
    lifetime = lifetime if 0 < lifetime <= 24 * 3600 else 3600
    directory = _guid_claim(access, "tid")
    if directory is None:
        raise SignInError(
            "signin_directory",
            "Microsoft did not say which directory you signed in to. Use a work or school "
            "account, or set it up yourself below.",
        )
    return UserToken(access, datetime.now(UTC) + timedelta(seconds=lifetime), directory)


class UserApi(AzureApi):
    """Resource Manager calls as the signed-in user (their delegated token)."""

    def __init__(self, token: UserToken) -> None:
        super().__init__(token.directory_id)
        self._user = token

    async def _headers(self, resource: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._user.access}"}


# --- what the user can pick -----------------------------------------------------------------


@dataclass
class Scopes:
    directory_id: str
    subscriptions: list[dict[str, str]] = field(default_factory=list)
    billing_accounts: list[dict[str, str]] = field(default_factory=list)


async def list_scopes(api: UserApi) -> Scopes:
    """The enabled subscriptions in the signed-in directory, and the EA/MCA billing accounts
    the user can read (others are listed as not supported)."""
    found = Scopes(api.directory_id)
    try:
        subs = await api.arm_list("/subscriptions", api_version=API["subscriptions"])
    except AzureError as exc:
        raise _refusal(exc, "list your subscriptions") from None
    for sub in subs:
        sid = str(sub.get("subscriptionId") or "").lower()
        tenant = str(sub.get("tenantId") or "").lower()
        if not GUID.fullmatch(sid) or (tenant and tenant != api.directory_id):
            continue
        found.subscriptions.append(
            {
                "id": sid,
                "name": str(sub.get("displayName") or sid)[:200],
                "state": str(sub.get("state") or ""),
            }
        )
    try:
        accounts = await api.arm_list(
            "/providers/Microsoft.Billing/billingAccounts", api_version=API["billing"]
        )
    except AzureError:
        accounts = []  # No billing role: subscriptions only.
    for acct in accounts:
        name = str(acct.get("name") or "")
        props = acct.get("properties") or {}
        agreement = str(props.get("agreementType") or "")
        if not re.fullmatch(r"[0-9A-Za-z:_.-]{1,128}", name):
            continue
        found.billing_accounts.append(
            {
                "id": name,
                "name": str(props.get("displayName") or name)[:200],
                "agreement": agreement,
                "supported": "yes" if agreement in SUPPORTED_AGREEMENTS else "no",
            }
        )
    found.subscriptions.sort(key=lambda s: s["name"].lower())
    return found


# --- the plan -------------------------------------------------------------------------------


def storage_name(tenant_id: uuid.UUID, subscription_id: str) -> str:
    """Deterministic per workspace and subscription, so a second run reuses the account:
    ``co`` + 22 hex characters (3-24 lowercase letters and digits, globally unique)."""
    digest = hashlib.sha256(f"{tenant_id}:{subscription_id.lower()}".encode()).hexdigest()
    return f"co{digest[:22]}"


def assignment_name(scope_id: str, role: str, principal: str) -> str:
    return str(uuid.uuid5(ASSIGNMENT_NAMESPACE, f"{scope_id.lower()}|{role}|{principal}"))


def _role_id(subscription: str, role: str) -> str:
    return f"/subscriptions/{subscription}/providers/Microsoft.Authorization/roleDefinitions/{role}"


@dataclass
class Plan:
    scope_type: azconn.ScopeType
    subscription_id: str  # the storage account's subscription (the scope, for a subscription)
    billing_account_id: str | None
    agreement: str | None
    location: str
    principal_id: str
    resource_group: str
    storage_account: str
    container: str = CONTAINER
    folder: str = FOLDER
    export: str = EXPORT

    @property
    def scope(self) -> str:
        return azconn.arm_scope(self.scope_type, (self.subscription_id,), self.billing_account_id)

    @property
    def account_id(self) -> str:
        return (
            self.billing_account_id
            if self.scope_type == "billing_account" and self.billing_account_id
            else self.subscription_id
        )

    @property
    def rg_id(self) -> str:
        return f"/subscriptions/{self.subscription_id}/resourceGroups/{self.resource_group}"

    @property
    def storage_id(self) -> str:
        return f"{self.rg_id}/providers/Microsoft.Storage/storageAccounts/{self.storage_account}"

    @property
    def container_id(self) -> str:
        return f"{self.storage_id}/blobServices/default/containers/{self.container}"

    def to_json(self) -> dict[str, Any]:
        return {
            "scopeType": self.scope_type,
            "subscriptionId": self.subscription_id,
            "billingAccountId": self.billing_account_id,
            "agreement": self.agreement,
            "location": self.location,
            "principalId": self.principal_id,
            "resourceGroup": self.resource_group,
            "storageAccount": self.storage_account,
            "container": self.container,
            "folder": self.folder,
            "export": self.export,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Plan:
        return cls(
            scope_type=data["scopeType"],
            subscription_id=data["subscriptionId"],
            billing_account_id=data.get("billingAccountId"),
            agreement=data.get("agreement"),
            location=data["location"],
            principal_id=data["principalId"],
            resource_group=data["resourceGroup"],
            storage_account=data["storageAccount"],
            container=data.get("container", CONTAINER),
            folder=data.get("folder", FOLDER),
            export=data.get("export", EXPORT),
        )

    def roles(self) -> list[tuple[str, str, str]]:
        """(step id, scope, role definition ID) of the Azure role assignments."""
        if self.scope_type == "subscription":
            sub = f"/subscriptions/{self.subscription_id}"
            return [
                ("role_reader", sub, READER),
                ("role_cost_reader", sub, COST_MANAGEMENT_READER),
                ("role_blob_reader", self.container_id, STORAGE_BLOB_DATA_READER),
            ]
        # A billing account: the billing role gives the bill; Reader on the storage account
        # lets validation read the ownership tag.
        return [
            ("role_reader", self.storage_id, READER),
            ("role_blob_reader", self.container_id, STORAGE_BLOB_DATA_READER),
        ]

    def steps(self) -> list[dict[str, str]]:
        """What will be created, in order, as the customer sees it before anything changes."""
        out: list[dict[str, str]] = []
        sub_roles = [r for r in self.roles() if r[1].count("/") == 2]
        for step, target, role in sub_roles:
            out.append(_step(step, f"{ROLE_NAMES[role]} role for Cloudoptics", target))
        if self.scope_type == "billing_account":
            label = (
                "EnrollmentReader billing role for Cloudoptics"
                if self.agreement == "EnterpriseAgreement"
                else "Billing account reader role for Cloudoptics"
            )
            out.append(_step("role_billing", label, self.scope))
        out += [
            _step(
                "provider",
                "Allow Cost Management exports",
                f"/subscriptions/{self.subscription_id}/providers/Microsoft.CostManagementExports",
            ),
            _step("resource_group", f"Resource group {self.resource_group}", self.rg_id),
            _step(
                "storage",
                f"Storage account {self.storage_account} (HTTPS only, no public access)",
                self.storage_id,
            ),
            _step("container", f"Private container {self.container}", self.container_id),
        ]
        for step, target, role in self.roles():
            if target.count("/") != 2:
                out.append(_step(step, f"{ROLE_NAMES[role]} role for Cloudoptics", target))
        out += [
            _step("tag", f"Tag {azconn.OWNERSHIP_TAG} on the storage account", self.storage_id),
            _step("export", f"Daily FOCUS cost export {self.export}", self.export_id),
            _step("run", "Run the export once now", self.export_id),
        ]
        return out

    @property
    def export_id(self) -> str:
        return f"{self.scope}/providers/Microsoft.CostManagement/exports/{self.export}"


def _step(step_id: str, label: str, target: str) -> dict[str, str]:
    return {"id": step_id, "label": label, "target": target}


async def service_principal(directory_id: str) -> str:
    """Our service principal's object ID in the customer's directory: the ``oid`` of our own
    app-only token there (the first consent has just created the principal; replication can
    take a moment, so a refusal is retried briefly)."""
    tokens = azclient.tokens()
    last: AzureAuthError | None = None
    for attempt in range(3):
        try:
            token = await tokens.token(directory_id, ARM_RESOURCE)
        except AzureAuthError as exc:
            last = exc
            if exc.kind != "consent":
                break
            tokens.forget(directory_id)
            if get_settings().environment != "test":
                await asyncio.sleep((attempt + 1) * POLL_WAIT)
            continue
        oid = _guid_claim(token, "oid")
        if oid is None:
            break
        return oid
    if last is not None and last.kind == "credential":
        raise SignInError(
            "signin_credential", "Cloudoptics could not sign in to Azure; we have been told."
        )
    raise SignInError(
        "signin_principal",
        "Cloudoptics could not find itself in your directory yet. Wait a minute and try "
        "again, or set it up yourself below.",
    )


def location_ok(value: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9]{2,40}", value))


async def make_plan(
    api: UserApi,
    tenant_id: uuid.UUID,
    *,
    scope_type: azconn.ScopeType,
    subscription_id: str,
    billing_account_id: str | None,
    location: str,
) -> Plan:
    """Check the pick against what the user's own sign-in can see, then the plan."""
    scopes = await list_scopes(api)
    subscription_id = subscription_id.lower()
    if subscription_id not in {s["id"] for s in scopes.subscriptions}:
        raise SignInError(
            "signin_scope", "Your sign-in can't see that subscription. Pick one from the list."
        )
    agreement = None
    if scope_type == "billing_account":
        match = next((b for b in scopes.billing_accounts if b["id"] == billing_account_id), None)
        if match is None:
            raise SignInError(
                "signin_scope",
                "Your sign-in can't see that billing account. Pick one from the list.",
            )
        if match["supported"] != "yes":
            raise SignInError(
                "signin_agreement",
                "Microsoft offers the FOCUS export only for Enterprise Agreements and Microsoft "
                "Customer Agreements. Connect a subscription instead.",
            )
        agreement = match["agreement"]
    principal = await service_principal(api.directory_id)
    return Plan(
        scope_type=scope_type,
        subscription_id=subscription_id,
        billing_account_id=billing_account_id if scope_type == "billing_account" else None,
        agreement=agreement,
        location=location,
        principal_id=principal,
        resource_group=RESOURCE_GROUP,
        storage_account=storage_name(tenant_id, subscription_id),
    )


# --- apply ----------------------------------------------------------------------------------


def _refusal(exc: AzureError, doing: str) -> SignInError:
    if exc.status == 401:
        return SignInError("signin_expired", SIGN_IN_AGAIN, 401)
    if exc.status == 403:
        return SignInError("signin_forbidden", f"Your account can't {doing}. Ask an Owner.")
    return SignInError("azure_error", f"Azure could not {doing} ({exc.code}). Try again.")


def _fail(step: str, exc: AzureError) -> SignInError:
    if exc.status == 401:
        return SignInError("signin_expired", SIGN_IN_AGAIN, 401)
    if exc.status == 403 or exc.code in ("AuthorizationFailed", "LinkedAuthorizationFailed"):
        if step.startswith("role_billing"):
            return SignInError("missing_billing_rights", NO_EA_RIGHTS, 403)
        if step.startswith("role_"):
            return SignInError("missing_role_rights", NO_ROLE_RIGHTS, 403)
        return SignInError("missing_write_rights", NO_WRITE_RIGHTS, 403)
    if exc.code == "StorageAccountAlreadyTaken":
        return SignInError(
            "storage_name_taken",
            "Azure says this storage account name belongs to someone else. Set it up yourself "
            "below, with a storage account of your own.",
            409,
        )
    return SignInError(
        "azure_error",
        f"Azure refused this step ({exc.code}). Try again: steps already done are kept and "
        "not made twice.",
        502,
    )


@dataclass
class Applied:
    log: list[dict[str, Any]]
    error: SignInError | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


ProgressHook = Any  # async callable(list[dict]) -> None


async def _ok(response: httpx.Response) -> httpx.Response:
    if response.status_code >= 400:
        raise azclient._error(response)
    return response


async def _wait(api: UserApi, response: httpx.Response) -> httpx.Response:
    """Follow a 202 Accepted (``Location``, ``Retry-After``) until the operation finishes."""
    for _ in range(POLL_ATTEMPTS):
        if response.status_code != 202:
            return await _ok(response)
        location = response.headers.get("location") or response.headers.get("azure-asyncoperation")
        if not location:
            return response
        try:
            wait = min(float(response.headers.get("retry-after") or POLL_WAIT), 10.0)
        except ValueError:
            wait = POLL_WAIT
        await asyncio.sleep(wait if get_settings().environment != "test" else 0)
        response = await api.call("GET", api.same_host(location), api_version=None)
    raise AzureError(0, "timeout", "Azure is still creating it. Try again in a minute.")


async def _role(api: UserApi, plan: Plan, scope_id: str, role: str) -> str:
    name = assignment_name(scope_id, role, plan.principal_id)
    body = {
        "properties": {
            "roleDefinitionId": _role_id(plan.subscription_id, role),
            "principalId": plan.principal_id,
            "principalType": "ServicePrincipal",
            "description": "Cloudoptics: read-only access for cost reports",
        }
    }
    response = await api.call(
        "PUT",
        f"{scope_id}/providers/Microsoft.Authorization/roleAssignments/{name}",
        api_version=API["authorization"],
        body=body,
    )
    if response.status_code == 409 and azclient._error(response).code == "RoleAssignmentExists":
        return "already there"
    await _ok(response)
    return "created" if response.status_code == 201 else "already there"


async def _billing_role(api: UserApi, plan: Plan) -> str:
    account = plan.billing_account_id or ""
    base = f"/providers/Microsoft.Billing/billingAccounts/{account}"
    if plan.agreement == "EnterpriseAgreement":
        name = assignment_name(plan.scope, ENROLLMENT_READER, plan.principal_id)
        response = await api.call(
            "PUT",
            f"{base}/billingRoleAssignments/{name}",
            api_version=API["billing_roles"],
            body={
                "properties": {
                    "principalId": plan.principal_id,
                    "principalTenantId": api.directory_id,
                    "roleDefinitionId": f"{base}/billingRoleDefinitions/{ENROLLMENT_READER}",
                }
            },
        )
    else:
        response = await api.call(
            "POST",
            f"{base}/createBillingRoleAssignment",
            api_version=API["billing_roles"],
            body={
                "principalId": plan.principal_id,
                "principalTenantId": api.directory_id,
                "roleDefinitionId": f"{base}/billingRoleDefinitions/{MCA_BILLING_ACCOUNT_READER}",
            },
        )
        if response.status_code == 409:
            return "already there"
        if response.status_code == 401:
            raise SignInError("signin_expired", SIGN_IN_AGAIN, 401)
        if response.status_code == 403:
            raise SignInError("missing_billing_rights", NO_MCA_RIGHTS, 403)
    response = await _wait(api, response)
    return "created" if response.status_code in (201, 202) else "done"


def export_body(plan: Plan, now: datetime) -> dict[str, Any]:
    start = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return {
        "properties": {
            "schedule": {
                "status": "Active",
                "recurrence": "Daily",
                # The start must be in the future (Exports - Create Or Update).
                "recurrencePeriod": {
                    "from": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "to": start.replace(year=start.year + 5).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            },
            "format": "Parquet",
            "compressionMode": "snappy",
            "dataOverwriteBehavior": "OverwritePreviousReport",
            "partitionData": True,
            "definition": {
                "type": "FocusCost",
                "timeframe": "MonthToDate",
                "dataSet": {
                    "granularity": "Daily",
                    "configuration": {"dataVersion": FOCUS_VERSION},
                },
            },
            "deliveryInfo": {
                "destination": {
                    "type": "AzureBlob",
                    "resourceId": plan.storage_id,
                    "container": plan.container,
                    "rootFolderPath": plan.folder,
                }
            },
        }
    }


async def _export(api: UserApi, plan: Plan) -> str:
    """Create, or update the existing one with its eTag (an update needs the latest)."""
    current = await api.call("GET", plan.export_id, api_version=API["cost_management"])
    body = export_body(plan, datetime.now(UTC))
    if current.status_code == 200:
        etag = (current.json() or {}).get("eTag")
        if etag:
            body["eTag"] = etag
    elif current.status_code != 404:
        await _ok(current)
    response = await _ok(
        await api.call("PUT", plan.export_id, api_version=API["cost_management"], body=body)
    )
    return "created" if response.status_code == 201 else "updated"


async def run_step(api: UserApi, plan: Plan, step: str, ownership_code: str) -> str:
    """One step: a single idempotent call (or GET then PUT for the export)."""
    roles = {s: (target, role) for s, target, role in plan.roles()}
    if step in roles:
        target, role = roles[step]
        return await _role(api, plan, target, role)
    if step == "role_billing":
        return await _billing_role(api, plan)
    if step == "provider":
        await _ok(
            await api.call(
                "POST",
                f"/subscriptions/{plan.subscription_id}/providers/"
                "Microsoft.CostManagementExports/register",
                api_version=API["resources"],
            )
        )
        return "registered"
    if step == "resource_group":
        response = await _ok(
            await api.call(
                "PUT",
                plan.rg_id,
                api_version=API["resources"],
                body={"location": plan.location, "tags": {"created-by": "cloudoptics"}},
            )
        )
        return "created" if response.status_code == 201 else "already there"
    if step == "storage":
        response = await api.call(
            "PUT",
            plan.storage_id,
            api_version=API["storage"],
            body={
                "location": plan.location,
                "kind": "StorageV2",
                "sku": {"name": "Standard_LRS"},
                "properties": {
                    "supportsHttpsTrafficOnly": True,
                    "minimumTlsVersion": "TLS1_2",
                    "allowBlobPublicAccess": False,
                },
            },
        )
        response = await _wait(api, response)
        return "created"
    if step == "container":
        response = await _ok(
            await api.call(
                "PUT",
                plan.container_id,
                api_version=API["storage"],
                body={"properties": {"publicAccess": "None"}},
            )
        )
        return "created" if response.status_code == 201 else "already there"
    if step == "tag":
        await _ok(
            await api.call(
                "PATCH",
                f"{plan.storage_id}/providers/Microsoft.Resources/tags/default",
                api_version=API["resources"],
                body={
                    "operation": "Merge",
                    "properties": {"tags": {azconn.OWNERSHIP_TAG: ownership_code}},
                },
            )
        )
        return "set"
    if step == "export":
        return await _export(api, plan)
    if step == "run":
        await _ok(
            await api.call("POST", f"{plan.export_id}/run", api_version=API["cost_management"])
        )
        return "started"
    raise ValueError(step)  # pragma: no cover - the plan only has the steps above


async def apply(
    api: UserApi, plan: Plan, ownership_code: str, progress: ProgressHook | None = None
) -> Applied:
    """Every step in order; the first failure stops the run (re-running is safe: each step
    is an idempotent PUT, or finds what is already there)."""
    steps = plan.steps()
    done: list[dict[str, Any]] = [{**s, "status": "pending"} for s in steps]
    for entry in done:
        entry["status"] = "running"
        if progress is not None:
            await progress(done)
        try:
            entry["result"] = await run_step(api, plan, entry["id"], ownership_code)
            entry["status"] = "done"
        except SignInError as exc:
            entry.update(status="failed", result=exc.message)
            return Applied(done, exc)
        except AzureError as exc:
            error = _fail(entry["id"], exc)
            entry.update(status="failed", result=error.message)
            return Applied(done, error)
        finally:
            entry["at"] = datetime.now(UTC).isoformat(timespec="seconds")
    if progress is not None:
        await progress(done)
    return Applied(done)


def deploy_url() -> str:
    """The portal's "Deploy to Azure" link for our template; the admin types in our object
    ID (Microsoft documents the link without parameter values)."""
    return "https://portal.azure.com/#create/Microsoft.Template/uri/" + quote(
        get_settings().azure_template_url, safe=""
    )


# --- the sign-in state and session rows -------------------------------------------------------

PURGE_TENANT = text(
    "UPDATE oauth_state SET token_enc = NULL WHERE token_enc IS NOT NULL AND expires_at <= now()"
)
PURGE_ALL = text("SELECT purge_signin_tokens()")
INSERT_STATE = text(
    "INSERT INTO oauth_state (id, tenant_id, user_id, provider, state_hash, verifier_enc, "
    "expires_at) VALUES (:id, :t, :u, 'azure', :h, :v, now() + make_interval(mins => :minutes))"
)
CONSUME_STATE = text(
    "UPDATE oauth_state SET used_at = now() WHERE state_hash = :h AND user_id = :u "
    "AND provider = 'azure' AND token_enc IS NULL AND directory_id IS NULL "
    "AND used_at IS NULL AND expires_at > now() RETURNING verifier_enc"
)
INSERT_SESSION = text(
    "INSERT INTO oauth_state (id, tenant_id, user_id, provider, state_hash, token_enc, "
    "directory_id, expires_at) VALUES (:id, :t, :u, 'azure', :h, :tok, :dir, :exp)"
)
READ_SESSION = text(
    "SELECT id, token_enc, directory_id, expires_at, detail FROM oauth_state "
    "WHERE state_hash = :h AND user_id = :u AND provider = 'azure' AND used_at IS NULL "
    "AND token_enc IS NOT NULL AND expires_at > now()"
)
SAVE_PLAN = text("UPDATE oauth_state SET detail = CAST(:d AS jsonb) WHERE id = :id")
# Single use: the update wins once and takes the token out of the row in the same statement.
TAKE_SESSION = text(
    "WITH s AS (SELECT id, token_enc, directory_id, expires_at, detail FROM oauth_state "
    "WHERE state_hash = :h AND user_id = :u AND provider = 'azure' AND used_at IS NULL "
    "AND token_enc IS NOT NULL AND expires_at > now() AND detail IS NOT NULL FOR UPDATE) "
    "UPDATE oauth_state o SET used_at = now(), token_enc = NULL FROM s WHERE o.id = s.id "
    "RETURNING s.id, s.token_enc, s.directory_id, s.expires_at, s.detail"
)
SAVE_PROGRESS = text("UPDATE oauth_state SET progress = CAST(:p AS jsonb) WHERE id = :id")
READ_PROGRESS = text(
    "SELECT progress FROM oauth_state WHERE state_hash = :h AND user_id = :u AND provider = 'azure'"
)


async def start(session: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID) -> str:
    """Record a new state for this user and workspace; the URL to send the browser to."""
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    await session.execute(PURGE_TENANT)
    await session.execute(
        INSERT_STATE,
        {
            "id": uuid7(),
            "t": tenant_id,
            "u": user_id,
            "h": handle_hash(state),
            "v": get_encryptor().encrypt(verifier, tenant_id),
            "minutes": STATE_MINUTES,
        },
    )
    return authorize_url(state, verifier)


async def consume_state(tenant_id: uuid.UUID, user_id: uuid.UUID, state: str) -> str:
    """Use a state up (committed at once, so a failed exchange cannot be replayed); its PKCE
    verifier. Raises ``StateRefusedError``."""
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=tenant_id, user_id=user_id)
        row = (
            await s.execute(CONSUME_STATE, {"h": handle_hash(state), "u": user_id})
        ).one_or_none()
    if row is None or row.verifier_enc is None:
        raise StateRefusedError
    return get_encryptor().decrypt(bytes(row.verifier_enc), tenant_id)


async def open_session(tenant_id: uuid.UUID, user_id: uuid.UUID, token: UserToken) -> str:
    """Keep the token encrypted for at most 15 minutes; the browser gets a random handle."""
    handle = secrets.token_urlsafe(32)
    expires = min(
        datetime.now(UTC) + timedelta(minutes=SESSION_MINUTES),
        token.expires_at - timedelta(minutes=2),
    )
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=tenant_id, user_id=user_id)
        await s.execute(PURGE_TENANT)
        await s.execute(
            INSERT_SESSION,
            {
                "id": uuid7(),
                "t": tenant_id,
                "u": user_id,
                "h": handle_hash(handle),
                "tok": get_encryptor().encrypt(token.access, tenant_id),
                "dir": token.directory_id,
                "exp": expires,
            },
        )
    return handle


def _token(row: Any, tenant_id: uuid.UUID) -> UserToken:
    access = get_encryptor().decrypt(bytes(row.token_enc), tenant_id)
    return UserToken(access, row.expires_at, str(row.directory_id))


async def read_session(
    tenant_id: uuid.UUID, user_id: uuid.UUID, handle: str
) -> tuple[uuid.UUID, UserToken]:
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=tenant_id, user_id=user_id)
        await s.execute(PURGE_TENANT)
        row = (
            await s.execute(READ_SESSION, {"h": handle_hash(handle), "u": user_id})
        ).one_or_none()
    if row is None:
        raise SessionRefusedError
    return row.id, _token(row, tenant_id)


async def save_plan(tenant_id: uuid.UUID, row_id: uuid.UUID, plan: Plan) -> None:
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=tenant_id)
        await s.execute(SAVE_PLAN, {"d": json.dumps(plan.to_json()), "id": row_id})


async def take_session(
    tenant_id: uuid.UUID, user_id: uuid.UUID, handle: str
) -> tuple[uuid.UUID, UserToken, Plan]:
    """Use the session up: the token leaves the database here, before any change in Azure."""
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=tenant_id, user_id=user_id)
        row = (
            await s.execute(TAKE_SESSION, {"h": handle_hash(handle), "u": user_id})
        ).one_or_none()
    if row is None:
        raise SessionRefusedError
    detail = row.detail if isinstance(row.detail, dict) else json.loads(row.detail)
    return row.id, _token(row, tenant_id), Plan.from_json(detail)


def progress_saver(tenant_id: uuid.UUID, row_id: uuid.UUID) -> ProgressHook:
    async def save(entries: list[dict[str, Any]]) -> None:
        async with get_sessionmaker()() as s, s.begin():
            await scope(s, tenant_id=tenant_id)
            await s.execute(SAVE_PROGRESS, {"p": json.dumps(entries), "id": row_id})

    return save


async def read_progress(
    tenant_id: uuid.UUID, user_id: uuid.UUID, handle: str
) -> list[dict[str, Any]] | None:
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=tenant_id, user_id=user_id)
        row = (
            await s.execute(READ_PROGRESS, {"h": handle_hash(handle), "u": user_id})
        ).one_or_none()
    if row is None or row.progress is None:
        return None
    data = row.progress if isinstance(row.progress, list) else json.loads(row.progress)
    return list(data)


async def purge_all() -> int:
    """Every workspace's expired sessions lose their token (the 5-minute job)."""
    async with get_sessionmaker()() as s, s.begin():
        return int((await s.execute(PURGE_ALL)).scalar_one())
