"""The one HTTP client the payment plug-ins use (ADR-032 section 2).

The secret key is sent only in the ``Authorization`` header; it never appears in a URL, a log
record, an exception or a ``repr``. Errors carry the HTTP status, Stripe's error ``code`` (else
its ``type``) and its ``param``, "the parameter related to the error" (docs.stripe.com/api/errors,
read 1 Jan 2027), so a refused request names the field it was refused for (STRIPE-ERROR-PARAM:
a database clock far behind Stripe's shows as ``param expires_at``). Each of those is kept only
when it has a name's shape (``NAME``), and nothing else of the answer is: never its ``message``
(which can quote what was sent), its ``doc_url`` or any value. Each call has a timeout; nothing
is retried here (a webhook event stays in the inbox and the sweep tries it again; a request
answers 502).

Only the provider's own API hosts are called: the base URLs are constants, not settings.

``set_transport`` swaps the transport (tests and E2E: the fakes in ``tests/fake_stripe.py`` and
``tests/fake_paystack.py``); nothing else in the code knows the fakes exist.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from cloudoptics.billing.providers.base import ProviderError

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(20.0, connect=10.0)
#: A provider object larger than this is refused (ours are a few kilobytes).
MAX_BYTES = 1024 * 1024
#: What of a provider's error object may be logged or kept: a name's shape only (Stripe's
#: ``code`` and ``type`` are snake_case words, its ``param`` a parameter's name such as
#: ``line_items[0][price]``). A name starts with a letter, so a string of digits (a card or
#: phone number, a one-time code) is never one; there is no dot, as Stripe nests a parameter's
#: name with brackets and a dot only ever appears in a value (``expand[]=payment_intent.customer``,
#: Expanding responses, read 1 Jan 2027), so a dotted word (``john.smith``) is not one either
#: (review of PR #278, N1). Anything else is left out whole, never cut down to fit.
NAME = re.compile(r"[a-z][a-z0-9_\[\]]{0,63}")

_transport: httpx.AsyncBaseTransport | None = None


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Send every provider request through ``transport`` (tests and E2E: the fakes)."""
    global _transport
    _transport = transport


async def call(
    provider: str,
    method: str,
    url: str,
    *,
    secret: str,
    headers: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    """One request; the JSON object answered, or ``ProviderError``. The answer is read as it
    streams in and refused once past ``MAX_BYTES``, so an answer without a length (or with a
    wrong one) is never held whole in memory first."""
    if not secret:
        raise ProviderError(f"{provider} is not configured", retry=False)
    sent = {"Authorization": f"Bearer {secret}", **(headers or {})}
    try:
        async with (
            httpx.AsyncClient(transport=_transport, timeout=TIMEOUT) as client,
            client.stream(
                method, url, headers=sent, data=form, json=body, params=params
            ) as response,
        ):
            status = response.status_code
            declared = response.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > MAX_BYTES:
                raise ProviderError(f"{provider} answered too much", status=status)
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > MAX_BYTES:
                    raise ProviderError(f"{provider} answered too much", status=status)
    except httpx.HTTPError as exc:
        log.warning("%s %s request failed: %s", provider, method, type(exc).__name__)
        raise ProviderError(f"{provider} could not be reached") from None
    try:
        payload = json.loads(bytes(raw)) if raw else None
    except ValueError:
        payload = None
    if status >= 400 or not isinstance(payload, dict):
        code, param = _error_names(payload)
        said = " ".join(
            part for part in (f"answered {status}", code, f"param {param}" if param else "") if part
        )
        log.warning("%s %s %s", provider, method, said)
        retry = status in (408, 409, 425, 429) or status >= 500
        raise ProviderError(
            f"{provider} {said}", status=status, retry=retry, code=code, param=param
        )
    return payload


def _named(value: object) -> str:
    """``value`` if it has a name's shape (``NAME``), else nothing."""
    return value if isinstance(value, str) and NAME.fullmatch(value) else ""


def _error_names(payload: object) -> tuple[str, str]:
    """Stripe: ``error.code`` (else ``error.type``) and ``error.param``, each only with a
    name's shape. Paystack: none documented beyond ``message``, which may quote the request, so
    nothing is kept."""
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return "", ""
    return _named(error.get("code")) or _named(error.get("type")), _named(error.get("param"))
