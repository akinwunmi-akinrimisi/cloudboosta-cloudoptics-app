"""Webhook signature checks (ADR-032 section 5), exactly as each vendor documents them.

Both run on the raw request body (the bytes received, before any JSON parsing) and compare in
constant time (``hmac.compare_digest``, OWASP ASVS 5.0 11.2.4). A failure raises
``SignatureError`` with a short reason that never contains a secret or a signature.

Stripe (docs.stripe.com/webhooks, read 25 Dec 2026): ``Stripe-Signature`` holds ``t`` and one
or more ``v1`` (several while an endpoint secret is rolled); ``v0`` and any other entry are
ignored. The expected ``v1`` is the hex HMAC-SHA256 of ``"{t}.{body}"`` keyed with the
endpoint's ``whsec_`` secret. Only after a signature matches is ``t`` checked against the
tolerance, which is never zero (Stripe: "Don't use a tolerance value of 0").

Paystack (read again 31 Dec 2026, PR #228 review round 6). Paystack signs every webhook with
the integration's secret key while it has one: ``x-paystack-signature``, the hex HMAC-SHA512 of
the body, no timestamp (docs-v2.paystack.com/docs/payments/webhooks). A webhook signing secret
(``whsec_``) is optional: made on the dashboard (API Configuration, Webhook Signing Secrets), it
adds ``Paystack-Signature: t=<unix seconds>,v1=<key id>:<signature>`` to each webhook, with two
``v1`` during a rotation, and while the secret key exists both headers are sent (Paystack
Support, "Restricted API keys and webhook signing secrets"). That signature is the hex
HMAC-SHA512 of ``t + "." + body`` keyed with the whole signing secret, key ids ``whk_``, ``t``
within 300 s either way (paystack.com/docs/payments/webhooks, "Signature validation", read 25
Dec 2026; that site answers 403 to automated reads). With a signing secret configured only
``Paystack-Signature`` is accepted, so the timestamped check is never downgraded; without one,
``x-paystack-signature`` is checked with the secret key.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Literal

from cloudoptics.platform.logs import OwnWords

TOLERANCE_SECONDS = 300

_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX128 = re.compile(r"[0-9a-f]{128}")
_KEY_ID = re.compile(r"whk_[A-Za-z0-9]{1,64}")
_TIMESTAMP = re.compile(r"\d{1,12}")

PaystackScheme = Literal["paystack-signature", "x-paystack-signature"]


class SignatureError(OwnWords, Exception):
    """The webhook is not from the vendor, or is too old: refused, nothing is stored. Each
    reason is fixed words (the raises below), logged as it is (docs/11g RB-26 quotes them)."""


def _entries(header: str) -> list[tuple[str, str]]:
    out = []
    for item in header.split(","):
        key, sep, value = item.strip().partition("=")
        if sep:
            out.append((key, value))
    return out


def _timestamp(entries: list[tuple[str, str]]) -> int:
    stamps = [value for key, value in entries if key == "t"]
    if len(stamps) != 1 or not _TIMESTAMP.fullmatch(stamps[0]):
        raise SignatureError("the signature header has no single timestamp")
    return int(stamps[0])


def _any_matches(expected: str, candidates: list[str]) -> bool:
    # Every candidate is compared (no early exit), each in constant time.
    results = [hmac.compare_digest(expected, candidate) for candidate in candidates]
    return any(results)


def _check_time(t: int, now: int, tolerance: int) -> None:
    if abs(now - t) > tolerance:
        raise SignatureError("the signature is outside the tolerance")


def verify_stripe(
    header: str | None,
    body: bytes,
    secret: str,
    *,
    now: int,
    tolerance: int = TOLERANCE_SECONDS,
) -> int:
    """Check a ``Stripe-Signature`` header; return its signed timestamp."""
    if tolerance <= 0:
        raise ValueError("the tolerance must be above zero")
    if not secret:
        raise SignatureError("the Stripe webhook secret is not configured")
    if header is None or not header.strip():
        raise SignatureError("the Stripe-Signature header is missing")
    entries = _entries(header)
    t = _timestamp(entries)
    signatures = [value for key, value in entries if key == "v1" and _HEX64.fullmatch(value)]
    if not signatures:
        raise SignatureError("the Stripe-Signature header has no v1 signature")
    expected = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    if not _any_matches(expected, signatures):
        raise SignatureError("no signature matches")
    _check_time(t, now, tolerance)
    return t


def verify_paystack(
    signature: str | None,
    legacy: str | None,
    body: bytes,
    *,
    signing_secret: str,
    secret_key: str,
    now: int,
    tolerance: int = TOLERANCE_SECONDS,
) -> PaystackScheme:
    """Check ``Paystack-Signature`` (or, with no signing secret configured, the legacy
    ``x-paystack-signature``); return which header was checked."""
    if tolerance <= 0:
        raise ValueError("the tolerance must be above zero")
    if signing_secret:
        if signature is None or not signature.strip():
            raise SignatureError("the Paystack-Signature header is missing")
        entries = _entries(signature)
        t = _timestamp(entries)
        signatures = []
        for key, value in entries:
            kid, sep, sig = value.partition(":")
            if key == "v1" and sep and _KEY_ID.fullmatch(kid) and _HEX128.fullmatch(sig):
                signatures.append(sig)
        if not signatures:
            raise SignatureError("the Paystack-Signature header has no v1 signature")
        expected = hmac.new(
            signing_secret.encode(), f"{t}.".encode() + body, hashlib.sha512
        ).hexdigest()
        if not _any_matches(expected, signatures):
            raise SignatureError("no signature matches")
        _check_time(t, now, tolerance)
        return "paystack-signature"
    if not secret_key:
        raise SignatureError("the Paystack webhook secret is not configured")
    if legacy is None or not legacy.strip():
        raise SignatureError("the x-paystack-signature header is missing")
    if not _HEX128.fullmatch(legacy):
        raise SignatureError("the x-paystack-signature header is malformed")
    expected = hmac.new(secret_key.encode(), body, hashlib.sha512).hexdigest()
    if not _any_matches(expected, [legacy]):
        raise SignatureError("no signature matches")
    return "x-paystack-signature"
