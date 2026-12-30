"""Bearer-token authentication.

Login, sign-up and MFA are handled by the OIDC provider (ADR-006); the API only verifies
access tokens. ``dev`` mode verifies HS256 tokens minted by ``/v1/dev/token`` so the app
runs locally and in Codespaces without a provider; settings refuse it in staging/prod.

WorkOS AuthKit access tokens are RS256 JWTs signed with keys published at
``/sso/jwks/<client_id>``. They carry ``sub`` and ``client_id`` but not the email by
default, so the verifier reads the email from the WorkOS API (cached per user) unless a JWT
template adds it. The issuer must equal, exactly, the one WorkOS publishes for this client in
its OpenID discovery document (``/user_management/<client_id>/.well-known/openid-
configuration``; it can name the environment's first client rather than this one), read
before the request takes a database connection and kept for ``ISSUER_TTL_SECONDS``. An
environment whose tokens use another issuer mode names it in ``CLOUDOPTICS_WORKOS_ISSUER``
instead. The ``client_id`` claim must be this application's, and an ``aud`` claim (none by
default; a JWT template can add one) must name it too.

MFA (tenant policy, FR-SEC-05): OIDC and dev tokens report it in the standard ``amr`` claim
(RFC 8176). WorkOS access tokens document no authentication-method claim (only ``sub``,
``sid``, ``iss``, ``org_id``, ``role``, ``permissions``, ``exp``, ``iat``), so for them the
signal is whether the user has an enrolled authentication factor (TOTP, the only type), read
from the User Management API only when a tenant requires MFA and cached briefly. That proves
enrolment, not that this session completed a challenge; AuthKit challenges enrolled users at
sign-in, but its MFA does not apply to SSO sign-ins.

Staff (``session_used_mfa``) are held to more: the token's session (``sid``), read from the
WorkOS sessions API, must be active, not created by impersonation, begun by a method AuthKit
asks an enrolled user's TOTP code for (``MFA_SESSION_METHODS``), and begun after the user's
first authenticator was enrolled. Anything else, SSO included, is refused. A confirmed session
is reused for ``SESSION_TTL_SECONDS``; a refusal or a failure is never cached, and a failure
is a ``ProviderError`` (503). It runs before the request takes a database connection.

That lookup runs while the request holds a database connection (it comes after the
membership query), so it is bounded (ADR-029 §8): one lookup per user at a time, at most
``FACTOR_LOOKUP_TIMEOUT_S``. When WorkOS fails or is slow, only an answer that denies may
stand in: a "no factor" answer from the past ``FACTOR_STALE_SECONDS``. A "has a factor"
answer is trusted for ``FACTOR_TTL_SECONDS`` and never after, since the factor may have been
removed since. With nothing to fall back on it fails closed (``ProviderError``: the
workspace that requires MFA answers 503). WorkOS refusing our API key (401/403) fails closed
at once, whatever is cached, and is logged as an error.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import Any, Protocol

import httpx
import jwt
from fastapi import HTTPException, Request, status
from starlette.concurrency import run_in_threadpool

from cloudoptics.platform.settings import Settings, get_settings

DEV_ISSUER = "cloudoptics-dev"
# RFC 8176 ``amr`` values that mean a second factor was used.
MFA_AMR = frozenset({"mfa", "otp", "hwk", "swk"})
# How long a WorkOS factor lookup is trusted; short so a removed factor is noticed quickly.
FACTOR_TTL_SECONDS = 60
#: How long one factor lookup may take: the request waiting for it holds a database connection.
FACTOR_LOOKUP_TIMEOUT_S = 2.0
#: How old a "no factor" answer may be and still stand in while WorkOS fails or is slow. It
#: only ever denies; a "has a factor" answer is never used past ``FACTOR_TTL_SECONDS``.
FACTOR_STALE_SECONDS = 3600
#: How a WorkOS session must have begun for a staff member: the methods AuthKit completes only
#: after an enrolled user's TOTP code (password, email code, social OAuth; WorkOS AuthKit MFA
#: docs). SSO is not one ("does not apply to SSO users"), nor impersonation, passkeys or the
#: other ``auth_method`` values (WorkOS Node SDK ``AuthMethod``): those are refused.
MFA_SESSION_METHODS = frozenset({"password", "magic_code", "oauth"})
#: How long a session confirmed to have used MFA is trusted before WorkOS is asked again. How
#: it began never changes; whether it is still active can, and a minute matches the factor
#: cache. Each check is two reads under WorkOS's per-environment User Management limit.
SESSION_TTL_SECONDS = 60
#: How long the session check (two reads) may take before it fails closed.
SESSION_LOOKUP_TIMEOUT_S = 3.0
#: A user's newest sessions read in one call (WorkOS's maximum page); the session a token
#: names is looked for among them, and refused if it is not there.
SESSIONS_PAGE = 100
#: How long the issuer WorkOS publishes for this client is reused before it is read again,
#: and how soon a failed read is tried again while the last one stands in.
ISSUER_TTL_SECONDS = 3600
ISSUER_RETRY_SECONDS = 60
#: How long reading the discovery document may take.
ISSUER_LOOKUP_TIMEOUT_S = 5.0

log = logging.getLogger(__name__)


class ProviderError(Exception):
    """The identity provider could not be used (a server-side problem, not a bad token)."""


class ProviderCredentialError(ProviderError):
    """The identity provider refused our own credential (401/403): a configuration fault,
    nothing to wait out."""


@dataclass(frozen=True)
class Claims:
    subject: str
    email: str
    name: str | None
    # Whether the provider confirmed the person owns the email; invitations need it.
    email_verified: bool = False
    # Whether this session used a second factor; None means the token cannot say and the
    # verifier's ``mfa_enrolled`` (or, for staff, ``session_used_mfa``) must be asked (WorkOS).
    mfa: bool | None = False
    # The provider's session the token belongs to (WorkOS ``sid``), when it names one.
    session_id: str | None = None


class TokenVerifier(Protocol):
    async def verify(self, token: str) -> Claims: ...

    async def mfa_enrolled(self, subject: str) -> bool: ...

    async def session_used_mfa(self, subject: str, session_id: str | None) -> bool: ...


def amr_has_mfa(payload: dict[str, Any]) -> bool:
    amr = payload.get("amr")
    return isinstance(amr, list) and any(isinstance(v, str) and v in MFA_AMR for v in amr)


def _claims(payload: dict[str, Any], *, verified: bool | None = None) -> Claims:
    email = payload.get("email")
    if not payload.get("sub") or not email:
        raise jwt.InvalidTokenError("token must carry sub and email")
    return Claims(
        subject=str(payload["sub"]),
        email=str(email),
        name=payload.get("name"),
        email_verified=payload.get("email_verified") is True if verified is None else verified,
        mfa=amr_has_mfa(payload),
    )


class _TokenOnlyMfa:
    async def mfa_enrolled(self, subject: str) -> bool:
        return False  # the token's amr claim is the only signal; Claims.mfa is never None

    async def session_used_mfa(self, subject: str, session_id: str | None) -> bool:
        return False  # as above: only the token's amr claim can say


class DevVerifier(_TokenOnlyMfa):
    def __init__(self, secret: str) -> None:
        self._secret = secret

    async def verify(self, token: str) -> Claims:
        payload = jwt.decode(
            token,
            self._secret,
            algorithms=["HS256"],
            issuer=DEV_ISSUER,
            audience="cloudoptics-api",
            options={"require": ["exp", "sub", "iss", "aud"]},
        )
        return _claims(payload, verified=True)  # dev only: there is no mailbox to confirm

    def mint(
        self,
        email: str,
        name: str | None = None,
        ttl_seconds: int = 8 * 3600,
        *,
        mfa: bool = False,
    ) -> str:
        now = int(time.time())
        payload: dict[str, Any] = {
            "iss": DEV_ISSUER,
            "aud": "cloudoptics-api",
            "sub": f"dev|{email.lower()}",
            "email": email.lower(),
            "name": name,
            "iat": now,
            "exp": now + ttl_seconds,
            "amr": ["pwd", "otp"] if mfa else ["pwd"],
        }
        return jwt.encode(payload, self._secret, algorithm="HS256")


class OidcVerifier(_TokenOnlyMfa):
    def __init__(self, issuer: str, audience: str, jwks_url: str) -> None:
        self._issuer = issuer
        self._audience = audience
        self._jwks = jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=3600)

    def _verify_sync(self, token: str) -> Claims:
        key = self._jwks.get_signing_key_from_jwt(token)
        payload = jwt.decode(
            token,
            key.key,
            algorithms=["RS256", "ES256"],
            issuer=self._issuer,
            audience=self._audience,
            options={"require": ["exp", "sub", "iss"]},
        )
        return _claims(payload)

    async def verify(self, token: str) -> Claims:
        return await run_in_threadpool(self._verify_sync, token)


@dataclass
class WorkOSVerifier:
    client_id: str
    api_key: str
    api_base: str = "https://api.workos.com"
    http: httpx.AsyncClient | None = None
    #: The issuer to compare instead of the published one (``CLOUDOPTICS_WORKOS_ISSUER``).
    expected_issuer: str = ""
    #: (when it was read, the issuer WorkOS publishes for this client).
    _issuer_known: tuple[float, str] | None = None
    _issuer_lookup: asyncio.Task[str] | None = None
    _profiles: dict[str, tuple[str, str | None, bool]] = field(default_factory=dict)
    _factors: dict[str, tuple[float, bool]] = field(default_factory=dict)
    _lookups: dict[str, asyncio.Task[bool]] = field(default_factory=dict)
    #: (user, session) -> until when a session confirmed to have used MFA is trusted.
    _staff_sessions: dict[tuple[str, str], float] = field(default_factory=dict)
    _session_lookups: dict[tuple[str, str], asyncio.Task[bool]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._jwks = jwt.PyJWKClient(
            f"{self.api_base}/sso/jwks/{self.client_id}", cache_keys=True, lifespan=3600
        )

    def _decode(self, token: str, issuer: str) -> dict[str, Any]:
        key = self._jwks.get_signing_key_from_jwt(token)
        payload: dict[str, Any] = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            # The audience is checked below, only when the token carries one.
            options={"require": ["exp", "sub", "iss"], "verify_aud": False},
        )
        iss = payload["iss"]
        if iss != issuer:
            raise jwt.InvalidIssuerError(f"issuer {iss!r} is not the one expected for this client")
        if "aud" in payload:
            aud = payload["aud"]
            named = [aud] if isinstance(aud, str) else aud if isinstance(aud, list) else []
            if self.client_id not in named:
                raise jwt.InvalidAudienceError("token audience does not name this client")
        # Required: without the claim, any token from the same WorkOS environment would pass.
        if payload.get("client_id") != self.client_id:
            raise jwt.InvalidTokenError("token was issued to another client")
        return payload

    async def issuer(self) -> str:
        """The issuer a token must carry: ``expected_issuer`` when set, else the one WorkOS
        publishes for this client, read once an hour (one read at a time). When a later read
        fails, the last published issuer stands in (it names WorkOS's issuer for this client,
        not anyone's access) and the read is tried again after ``ISSUER_RETRY_SECONDS``; with
        none read yet, ``ProviderError`` (503)."""
        if self.expected_issuer:
            return self.expected_issuer
        known = self._issuer_known
        if known is not None and time.monotonic() - known[0] < ISSUER_TTL_SECONDS:
            return known[1]
        loop = asyncio.get_running_loop()
        lookup = self._issuer_lookup
        if lookup is None or lookup.done() or lookup.get_loop() is not loop:
            lookup = loop.create_task(self._read_issuer())
            lookup.add_done_callback(lambda done: done.cancelled() or done.exception())
            self._issuer_lookup = lookup
        try:
            return await asyncio.shield(lookup)
        except (ProviderError, TimeoutError, httpx.HTTPError, ValueError) as exc:
            failed = f"WorkOS discovery document not read ({type(exc).__name__})"
            if known is None:
                raise ProviderError(failed) from exc
            log.warning("%s; the issuer read before stands in", failed)
            retry_at = time.monotonic() - ISSUER_TTL_SECONDS + ISSUER_RETRY_SECONDS
            self._issuer_known = (retry_at, known[1])
            return known[1]

    async def _read_issuer(self) -> str:
        url = (
            f"{self.api_base.rstrip('/')}/user_management/{self.client_id}"
            "/.well-known/openid-configuration"
        )
        async with asyncio.timeout(ISSUER_LOOKUP_TIMEOUT_S):
            client = self.http or httpx.AsyncClient(timeout=ISSUER_LOOKUP_TIMEOUT_S)
            try:
                res = await client.get(url, timeout=ISSUER_LOOKUP_TIMEOUT_S)
            finally:
                if self.http is None:
                    await client.aclose()
        if res.status_code != 200:
            raise ProviderError(f"WorkOS discovery document returned {res.status_code}")
        issuer = _json_object(res, "discovery document").get("issuer")
        if not isinstance(issuer, str) or not issuer.startswith("https://"):
            raise ProviderError("WorkOS discovery document names no https issuer")
        self._issuer_known = (time.monotonic(), issuer)
        return issuer

    async def _profile(self, user_id: str) -> tuple[str, str | None, bool]:
        if user_id not in self._profiles:
            if not self.api_key:
                raise jwt.InvalidTokenError("token has no email and no WorkOS API key is set")
            client = self.http or httpx.AsyncClient(timeout=10)
            try:
                res = await client.get(
                    f"{self.api_base}/user_management/users/{user_id}",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
            finally:
                if self.http is None:
                    await client.aclose()
            if res.status_code == 404:
                raise jwt.InvalidTokenError("user not found in WorkOS")
            if res.status_code != 200:
                # 401/403 here means the API key is wrong for this client's environment.
                raise ProviderError(f"WorkOS user lookup returned {res.status_code}")
            user = _json_object(res, "user lookup")
            if not isinstance(user.get("email"), str):
                raise ProviderError("WorkOS user lookup returned no email")
            name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p)
            profile = (user["email"], name or None, user.get("email_verified") is True)
            if not profile[2]:
                return profile  # read again next time: the person may confirm it meanwhile
            self._profiles[user_id] = profile
        return self._profiles[user_id]

    async def mfa_enrolled(self, subject: str) -> bool:
        """Whether the WorkOS user has an enrolled authentication factor (cached briefly).

        GET /user_management/users/{id}/auth_factors lists the user's factors; TOTP is the
        only type. AuthKit challenges a user with a factor at sign-in, so this is the closest
        signal WorkOS offers; it does not prove that this particular session was challenged.
        Bounded as the module docstring says: one lookup per user at a time, a time limit,
        on failure an old "no factor" answer only, else ``ProviderError``.
        """
        user_id = subject.removeprefix("workos|")
        cached = self._factors.get(user_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        if not self.api_key:
            raise ProviderError("checking MFA needs the WorkOS API key")
        loop = asyncio.get_running_loop()
        lookup = self._lookups.get(user_id)
        if lookup is None or lookup.get_loop() is not loop:
            lookup = loop.create_task(self._lookup_factors(user_id))
            self._lookups[user_id] = lookup
            lookup.add_done_callback(lambda done: self._lookup_done(user_id, done))
        try:
            # shield: a request that goes away does not cancel the others' lookup.
            return await asyncio.shield(lookup)
        except ProviderCredentialError:
            raise  # our key is wrong: closed, no cached answer stands in
        except (ProviderError, TimeoutError, httpx.HTTPError, ValueError) as exc:
            known = self._factors.get(user_id)
            age = time.monotonic() - (known[0] - FACTOR_TTL_SECONDS) if known else None
            # Only "no factor" may stand in: it denies, as a fresh check might. An old "has a
            # factor" could let in someone who has removed theirs since (ADR-029 §8).
            if known is None or known[1] or age is None or age > FACTOR_STALE_SECONDS:
                failed = f"WorkOS auth factor lookup failed ({type(exc).__name__})"
                raise ProviderError(failed) from exc
            log.warning(
                "WorkOS factor lookup failed (%s); using its no-factor answer from %.0f s ago",
                type(exc).__name__,
                age,
            )
            return False

    def _lookup_done(self, user_id: str, done: asyncio.Task[bool]) -> None:
        if self._lookups.get(user_id) is done:
            del self._lookups[user_id]
        if not done.cancelled():
            done.exception()  # read here too, for when every waiter has gone

    async def _lookup_factors(self, user_id: str) -> bool:
        async with asyncio.timeout(FACTOR_LOOKUP_TIMEOUT_S):
            client = self.http or httpx.AsyncClient(timeout=FACTOR_LOOKUP_TIMEOUT_S)
            try:
                res = await client.get(
                    f"{self.api_base}/user_management/users/{user_id}/auth_factors",
                    params={"limit": 1},
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    timeout=FACTOR_LOOKUP_TIMEOUT_S,
                )
            finally:
                if self.http is None:
                    await client.aclose()
        if res.status_code in (401, 403):
            # Our API key is wrong for this environment; the key itself is never logged.
            log.error("WorkOS refused the API key on the auth factor lookup (%s)", res.status_code)
            raise ProviderCredentialError(f"WorkOS auth factor lookup returned {res.status_code}")
        if res.status_code != 200:
            raise ProviderError(f"WorkOS auth factor lookup returned {res.status_code}")
        data = _json_object(res, "auth factor lookup").get("data")
        # The documented answer lists factor objects; any other "data" counts as no factor.
        enrolled = isinstance(data, list) and any(isinstance(f, dict) for f in data)
        self._factors[user_id] = (time.monotonic() + FACTOR_TTL_SECONDS, enrolled)
        return enrolled

    async def session_used_mfa(self, subject: str, session_id: str | None) -> bool:
        """Whether this WorkOS session used MFA, as far as WorkOS records it (module
        docstring): GET /user_management/users/{id}/sessions for the session the token names,
        then the user's first authenticator (GET .../auth_factors, oldest first). A token with
        no session is refused without asking. One lookup per session at a time, within
        ``SESSION_LOOKUP_TIMEOUT_S``; a "yes" is reused for ``SESSION_TTL_SECONDS``. WorkOS
        refusing our key (401/403), failing or timing out is a ``ProviderError``: fail closed.
        """
        if not session_id:
            return False
        key = (subject.removeprefix("workos|"), session_id)
        until = self._staff_sessions.get(key)
        if until is not None and until > time.monotonic():
            return True
        if not self.api_key:
            raise ProviderError("checking the session needs the WorkOS API key")
        loop = asyncio.get_running_loop()
        lookup = self._session_lookups.get(key)
        if lookup is None or lookup.get_loop() is not loop:
            lookup = loop.create_task(self._check_session(*key))
            self._session_lookups[key] = lookup
            lookup.add_done_callback(lambda done: self._session_lookup_done(key, done))
        try:
            return await asyncio.shield(lookup)
        except ProviderError:
            raise
        except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise ProviderError(f"WorkOS session lookup failed ({type(exc).__name__})") from exc

    def _session_lookup_done(self, key: tuple[str, str], done: asyncio.Task[bool]) -> None:
        if self._session_lookups.get(key) is done:
            del self._session_lookups[key]
        if not done.cancelled():
            done.exception()  # read here too, for when every waiter has gone

    async def _check_session(self, user_id: str, session_id: str) -> bool:
        async with asyncio.timeout(SESSION_LOOKUP_TIMEOUT_S):
            sessions = await self._list(
                f"/user_management/users/{user_id}/sessions",
                {"limit": SESSIONS_PAGE, "order": "desc"},
                "session",
            )
            found = next((s for s in sessions if s.get("id") == session_id), None)
            if found is None or not _session_may_have_used_mfa(found):
                return False
            factors = await self._list(
                f"/user_management/users/{user_id}/auth_factors",
                {"limit": 1, "order": "asc"},
                "auth factor",
            )
        if not factors or _instant(factors[0]["created_at"]) > _instant(found["created_at"]):
            return False  # no authenticator when this session began: none was asked for
        self._staff_sessions[(user_id, session_id)] = time.monotonic() + SESSION_TTL_SECONDS
        return True

    async def _list(self, path: str, params: dict[str, Any], what: str) -> list[dict[str, Any]]:
        """One page of a User Management list, its ``data``; our key refused is logged."""
        client = self.http or httpx.AsyncClient(timeout=SESSION_LOOKUP_TIMEOUT_S)
        try:
            res = await client.get(
                f"{self.api_base}{path}",
                params=params,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=SESSION_LOOKUP_TIMEOUT_S,
            )
        finally:
            if self.http is None:
                await client.aclose()
        if res.status_code in (401, 403):
            log.error("WorkOS refused the API key on the %s lookup (%s)", what, res.status_code)
            raise ProviderCredentialError(f"WorkOS {what} lookup returned {res.status_code}")
        if res.status_code != 200:
            raise ProviderError(f"WorkOS {what} lookup returned {res.status_code}")
        data = _json_object(res, f"{what} lookup").get("data")
        if not isinstance(data, list) or not all(isinstance(d, dict) for d in data):
            raise ProviderError(f"WorkOS {what} lookup returned no list")
        return data

    async def verify(self, token: str) -> Claims:
        payload = await run_in_threadpool(self._decode, token, await self.issuer())
        email, name = payload.get("email"), payload.get("name")
        verified = payload.get("email_verified") is True
        if not email:
            email, name, verified = await self._profile(str(payload["sub"]))
        return Claims(
            subject=f"workos|{payload['sub']}",
            email=str(email),
            name=name,
            email_verified=verified,
            # Honour amr if a token ever carries it; otherwise ask WorkOS when it matters.
            mfa=amr_has_mfa(payload) if "amr" in payload else None,
            session_id=str(payload["sid"]) if payload.get("sid") else None,
        )


def _json_object(res: httpx.Response, what: str) -> dict[str, Any]:
    """A WorkOS answer's JSON object; any other body is a ``ProviderError`` (503)."""
    try:
        body = res.json()
    except ValueError as exc:
        raise ProviderError(f"WorkOS {what} returned no JSON") from exc
    if not isinstance(body, dict):
        raise ProviderError(f"WorkOS {what} returned no JSON object")
    return body


def _session_may_have_used_mfa(session: dict[str, Any]) -> bool:
    """What a WorkOS session object says before the authenticator's date is compared: still
    active, not impersonated, and begun by a method that asks an enrolled user's code."""
    return (
        session.get("status") == "active"
        and not session.get("impersonator")
        and session.get("auth_method") in MFA_SESSION_METHODS
    )


def _instant(value: Any) -> datetime:
    """A WorkOS timestamp (ISO 8601, ``Z``); anything else is a ``ValueError``."""
    if not isinstance(value, str):
        raise ValueError("not a timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("a timestamp without a time zone")
    return parsed


def build_verifier(settings: Settings) -> TokenVerifier:
    if settings.auth_mode == "oidc" and settings.workos_client_id:
        return WorkOSVerifier(
            settings.workos_client_id,
            settings.workos_api_key,
            settings.workos_api_base,
            expected_issuer=settings.workos_issuer,
        )
    if settings.auth_mode == "oidc":
        return OidcVerifier(settings.oidc_issuer, settings.oidc_audience, settings.oidc_jwks_url)
    return DevVerifier(settings.dev_auth_secret)


@lru_cache
def get_verifier() -> TokenVerifier:
    return build_verifier(get_settings())


async def bearer_claims(request: Request) -> Claims:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    settings = get_settings()
    if settings.auth_mode == "oidc" and not settings.oidc_configured:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Sign-in is not configured yet")
    try:
        return await get_verifier().verify(token)
    except ProviderError as exc:
        log.error("sign-in provider error: %s", exc)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Could not read your profile from the sign-in provider",
        ) from exc
    except jwt.PyJWTError as exc:
        # The text can quote the token's unverified header (an unknown key's ``kid``), so it
        # is logged escaped, on one line: newlines and control characters stay visible.
        log.warning("rejected bearer token: %s %s", type(exc).__name__, repr(str(exc)))
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
