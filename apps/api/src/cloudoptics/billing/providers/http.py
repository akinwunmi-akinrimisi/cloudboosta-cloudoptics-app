"""The one HTTP client the payment plug-ins use (ADR-032 section 2).

The secret key is sent only in the ``Authorization`` header; it never appears in a URL, a log
record, an exception or a ``repr``. Errors carry the HTTP status and the provider's error code
or type, nothing from the request. Each call has a timeout; nothing is retried here (a webhook
event stays in the inbox and the sweep tries it again; a request answers 502).

Only the provider's own API hosts are called: the base URLs are constants, not settings.

``set_transport`` swaps the transport (tests and E2E: the fakes in ``tests/fake_stripe.py`` and
``tests/fake_paystack.py``); nothing else in the code knows the fakes exist.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from cloudoptics.billing.providers.base import ProviderError

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(20.0, connect=10.0)
#: A provider object larger than this is refused (ours are a few kilobytes).
MAX_BYTES = 1024 * 1024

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
        code = _error_code(payload)
        log.warning("%s %s answered %s %s", provider, method, status, code)
        retry = status in (408, 409, 425, 429) or status >= 500
        raise ProviderError(
            f"{provider} answered {status} {code}".strip(), status=status, retry=retry, code=code
        )
    return payload


def _error_code(payload: object) -> str:
    """Stripe: ``error.code`` or ``error.type``; Paystack: none documented beyond ``message``,
    which may quote the request, so it is not kept."""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            for key in ("code", "type"):
                value = error.get(key)
                if isinstance(value, str) and value.replace("_", "").isalnum():
                    return value[:60]
    return ""
