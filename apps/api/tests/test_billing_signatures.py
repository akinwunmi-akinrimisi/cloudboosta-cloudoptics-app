"""Webhook signature checks (PRD v2 4a, ADR-032 section 5), against each vendor's documented
scheme (read 25 Dec 2026):

- Stripe (docs.stripe.com/webhooks, "Verify signatures manually"): ``Stripe-Signature:
  t=...,v1=...[,v1=...][,v0=...]``; the expected ``v1`` is an HMAC-SHA256 of ``"{t}.{raw body}"``
  keyed with the endpoint's ``whsec_`` secret; compare against every ``v1`` in constant time;
  only then check the timestamp against a tolerance (5 minutes by default; never 0); ignore
  ``v0`` and any other entry.
- Paystack (paystack.com/docs/payments/webhooks, "Signature validation"): ``Paystack-Signature:
  t=...,v1=whk_<id>:<hex>[,v1=...]``; reject when ``t`` is more than 300 s either side of the
  server's time; HMAC-SHA512 of ``t + "." + raw body`` keyed with the whole ``whsec_`` signing
  secret; any ``v1`` matching in constant time. Until the integration has a signing secret, the
  legacy ``x-paystack-signature`` (HMAC-SHA512 of the raw body, keyed with the secret key, no
  timestamp) is checked instead; once a signing secret is configured, the legacy header is
  never accepted (no downgrade).
"""

from __future__ import annotations

import hashlib
import hmac

import pytest

from cloudoptics.billing import signatures
from cloudoptics.billing.signatures import SignatureError

# Made-up test values, built at run time like the fakes' (never a real secret).
STRIPE_SECRET = "whsec_" + "1" * 32
OLD_STRIPE_SECRET = "whsec_" + "2" * 32
PAYSTACK_SIGNING = "whsec_" + "3" * 32
PAYSTACK_KEY = "sk_test_" + "4" * 40
NOW = 1_800_000_000
BODY = b'{"id": "evt_1", "object": "event", "type": "invoice.paid"}'


def stripe_v1(secret: str, t: int, body: bytes = BODY) -> str:
    return hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()


def paystack_v1(secret: str, t: int, body: bytes = BODY) -> str:
    return hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha512).hexdigest()


def paystack_legacy(key: str, body: bytes = BODY) -> str:
    return hmac.new(key.encode(), body, hashlib.sha512).hexdigest()


def check_stripe(header: str | None, body: bytes = BODY, now: int = NOW) -> int:
    return signatures.verify_stripe(header, body, STRIPE_SECRET, now=now)


# --- Stripe ----------------------------------------------------------------------------------


def test_stripe_good_signature_passes_and_gives_the_signed_time() -> None:
    assert check_stripe(f"t={NOW},v1={stripe_v1(STRIPE_SECRET, NOW)}") == NOW


@pytest.mark.parametrize("header", [None, "", "   "])
def test_stripe_missing_header_is_refused(header: str | None) -> None:
    with pytest.raises(SignatureError, match="missing"):
        check_stripe(header)


@pytest.mark.parametrize(
    "header",
    [
        f"v1={'a' * 64}",  # no timestamp
        f"t={NOW}",  # no v1
        f"t={NOW},v0={'a' * 64}",  # only a sandbox v0
        f"t=abc,v1={'a' * 64}",  # timestamp not a number
        f"t={NOW},t={NOW},v1={'a' * 64}",  # two timestamps
        "garbage",
    ],
)
def test_stripe_malformed_header_is_refused(header: str) -> None:
    with pytest.raises(SignatureError):
        check_stripe(header)


def test_stripe_a_second_timestamp_is_refused_even_beside_a_good_signature() -> None:
    # Which ``t`` was signed would be ambiguous (found by mutation testing): one only.
    good = stripe_v1(STRIPE_SECRET, NOW)
    for header in (f"t={NOW},t={NOW - 9999},v1={good}", f"t={NOW},v1={good},t={NOW}"):
        with pytest.raises(SignatureError, match="single timestamp"):
            check_stripe(header)


def test_stripe_bad_signature_is_refused() -> None:
    with pytest.raises(SignatureError, match="no signature matches"):
        check_stripe(f"t={NOW},v1={stripe_v1('whsec_someone_else', NOW)}")


def test_stripe_signature_over_another_body_is_refused() -> None:
    signed = stripe_v1(STRIPE_SECRET, NOW, b'{"id": "evt_1", "amount": 100}')
    with pytest.raises(SignatureError, match="no signature matches"):
        check_stripe(f"t={NOW},v1={signed}", b'{"id": "evt_1", "amount": 1}')


def test_stripe_signature_with_a_changed_timestamp_is_refused() -> None:
    """The timestamp is signed: moving it into the window breaks the signature (replay)."""
    old = NOW - 3600
    with pytest.raises(SignatureError, match="no signature matches"):
        check_stripe(f"t={NOW},v1={stripe_v1(STRIPE_SECRET, old)}")


@pytest.mark.parametrize("age", [301, 3600, -301])
def test_stripe_expired_or_future_signature_is_refused(age: int) -> None:
    t = NOW - age
    with pytest.raises(SignatureError, match="outside the tolerance"):
        check_stripe(f"t={t},v1={stripe_v1(STRIPE_SECRET, t)}")


@pytest.mark.parametrize("age", [0, 299, 300, -300])
def test_stripe_signature_inside_the_tolerance_passes(age: int) -> None:
    t = NOW - age
    assert check_stripe(f"t={t},v1={stripe_v1(STRIPE_SECRET, t)}") == t


def test_stripe_a_replayed_valid_header_is_refused_after_the_tolerance() -> None:
    header = f"t={NOW},v1={stripe_v1(STRIPE_SECRET, NOW)}"
    assert check_stripe(header) == NOW
    with pytest.raises(SignatureError, match="outside the tolerance"):
        check_stripe(header, now=NOW + 301)


def test_stripe_any_of_several_v1_signatures_may_match_during_secret_rolling() -> None:
    header = f"t={NOW},v1={stripe_v1(OLD_STRIPE_SECRET, NOW)},v1={stripe_v1(STRIPE_SECRET, NOW)}"
    assert check_stripe(header) == NOW


def test_stripe_ignores_v0_and_unknown_entries_in_any_order() -> None:
    header = (
        f"destination=we_1,v0={stripe_v1(STRIPE_SECRET, NOW)},secret=whsec_x,"
        f"v1={stripe_v1(STRIPE_SECRET, NOW)},payload=x,t={NOW}"
    )
    assert check_stripe(header) == NOW


def test_stripe_a_v0_signature_alone_is_never_enough() -> None:
    with pytest.raises(SignatureError):
        check_stripe(f"t={NOW},v0={stripe_v1(STRIPE_SECRET, NOW)}")


def test_stripe_uppercase_hex_is_not_the_documented_form_and_is_refused() -> None:
    with pytest.raises(SignatureError):
        check_stripe(f"t={NOW},v1={stripe_v1(STRIPE_SECRET, NOW).upper()}")


def test_stripe_without_a_configured_secret_nothing_passes() -> None:
    with pytest.raises(SignatureError, match="not configured"):
        signatures.verify_stripe(f"t={NOW},v1={stripe_v1('', NOW)}", BODY, "", now=NOW)


def test_stripe_tolerance_must_be_positive() -> None:
    with pytest.raises(ValueError, match="tolerance"):
        signatures.verify_stripe(
            f"t={NOW},v1={stripe_v1(STRIPE_SECRET, NOW)}", BODY, STRIPE_SECRET, now=NOW, tolerance=0
        )


def test_stripe_comparison_is_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str]] = []
    real = hmac.compare_digest

    def spy(a: str, b: str) -> bool:
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(signatures.hmac, "compare_digest", spy)
    check_stripe(f"t={NOW},v1={'0' * 64},v1={stripe_v1(STRIPE_SECRET, NOW)}")
    assert len(seen) == 2


# --- Paystack --------------------------------------------------------------------------------


def check_paystack(
    signature: str | None,
    legacy: str | None = None,
    *,
    body: bytes = BODY,
    now: int = NOW,
    signing: str = PAYSTACK_SIGNING,
    key: str = PAYSTACK_KEY,
) -> str:
    return signatures.verify_paystack(
        signature, legacy, body, signing_secret=signing, secret_key=key, now=now
    )


def ps_header(*sigs: str, t: int = NOW) -> str:
    return ",".join([f"t={t}", *(f"v1=whk_3f9a1c2e:{s}" for s in sigs)])


def test_paystack_good_signature_passes() -> None:
    assert check_paystack(ps_header(paystack_v1(PAYSTACK_SIGNING, NOW))) == "paystack-signature"


@pytest.mark.parametrize("age", [301, 7200, -301])
def test_paystack_expired_or_future_signature_is_refused(age: int) -> None:
    t = NOW - age
    with pytest.raises(SignatureError, match="outside the tolerance"):
        check_paystack(ps_header(paystack_v1(PAYSTACK_SIGNING, t), t=t))


def test_paystack_bad_signature_is_refused() -> None:
    with pytest.raises(SignatureError, match="no signature matches"):
        check_paystack(ps_header(paystack_v1("whsec_someone_else", NOW)))


def test_paystack_tampered_body_is_refused() -> None:
    signed = paystack_v1(PAYSTACK_SIGNING, NOW, b'{"event":"charge.success","data":{"amount":1}}')
    with pytest.raises(SignatureError, match="no signature matches"):
        check_paystack(ps_header(signed), body=b'{"event":"charge.success","data":{"amount":9}}')


def test_paystack_any_of_two_signatures_may_match_during_rotation() -> None:
    header = ps_header(paystack_v1("whsec_old", NOW), paystack_v1(PAYSTACK_SIGNING, NOW))
    assert check_paystack(header) == "paystack-signature"


def test_paystack_ignores_other_fields() -> None:
    header = f"v2=x,{ps_header(paystack_v1(PAYSTACK_SIGNING, NOW))},foo=bar"
    assert check_paystack(header) == "paystack-signature"


@pytest.mark.parametrize(
    "header",
    [
        f"t={NOW}",
        f"t={NOW},v1={'a' * 128}",  # no key id
        f"t={NOW},v1=key:{'a' * 128}",  # key id without whk_
        f"v1=whk_1:{'a' * 128}",  # no timestamp
        "",
    ],
)
def test_paystack_malformed_header_is_refused(header: str) -> None:
    with pytest.raises(SignatureError):
        check_paystack(header)


def test_paystack_a_good_signature_under_a_key_id_of_another_shape_is_not_read() -> None:
    """Review round 7 (the reviewer's W3): only a ``whk_<id>`` key id is read (the search
    engine's copy of Paystack's guide shows ``v1=whk_3f9a1c2e:...``; the Help Center shows
    ``key_id``). A good signature under another id is refused, so the check fails closed if
    Paystack's ids differ; owner action 3's test event finds that before it is relied on."""
    good = paystack_v1(PAYSTACK_SIGNING, NOW)
    with pytest.raises(SignatureError):
        check_paystack(f"t={NOW},v1=key_3f9a1c2e:{good}")


def test_paystack_a_second_timestamp_is_refused_even_beside_a_good_signature() -> None:
    good = paystack_v1(PAYSTACK_SIGNING, NOW)
    with pytest.raises(SignatureError, match="single timestamp"):
        check_paystack(f"t={NOW},t={NOW - 9999},v1=whk_3f9a1c2e:{good}")


def test_paystack_with_a_signing_secret_the_legacy_header_is_never_enough() -> None:
    """No downgrade: an attacker cannot drop the timestamped header and replay a legacy one."""
    with pytest.raises(SignatureError, match="missing"):
        check_paystack(None, paystack_legacy(PAYSTACK_KEY))


def test_paystack_legacy_header_is_checked_without_a_signing_secret() -> None:
    assert check_paystack(None, paystack_legacy(PAYSTACK_KEY), signing="") == "x-paystack-signature"


def test_paystack_legacy_header_with_a_bad_signature_is_refused() -> None:
    with pytest.raises(SignatureError, match="no signature matches"):
        check_paystack(None, paystack_legacy("sk_test_other"), signing="")


def test_paystack_legacy_header_missing_is_refused() -> None:
    with pytest.raises(SignatureError, match="missing"):
        check_paystack(None, None, signing="")


def test_paystack_legacy_header_must_be_128_lowercase_hex() -> None:
    with pytest.raises(SignatureError):
        check_paystack(None, paystack_legacy(PAYSTACK_KEY).upper(), signing="")


def test_paystack_without_any_secret_nothing_passes() -> None:
    with pytest.raises(SignatureError, match="not configured"):
        check_paystack(None, paystack_legacy(""), signing="", key="")


def test_paystack_comparison_is_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str]] = []
    real = hmac.compare_digest

    def spy(a: str, b: str) -> bool:
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(signatures.hmac, "compare_digest", spy)
    check_paystack(ps_header("0" * 128, paystack_v1(PAYSTACK_SIGNING, NOW)))
    assert len(seen) == 2
    seen.clear()
    check_paystack(None, paystack_legacy(PAYSTACK_KEY), signing="")
    assert len(seen) == 1


def test_paystack_the_documented_header_shape_is_read() -> None:
    """Paystack Support, "Restricted API keys and webhook signing secrets" (read 31 Dec 2026)
    shows the header as ``t=1730800000,v1=key_id:signature`` (the time Paystack sent it, then
    the signing secret's id and the signature), with two ``v1`` during a rotation. It gives no
    secret or body to check a signature against, so the signature here is computed by the rule
    the webhooks page states (HMAC-SHA512 of ``t.body`` with the whole signing secret)."""
    t = 1730800000
    one = f"t={t},v1=whk_3f9a1c2e:{paystack_v1(PAYSTACK_SIGNING, t)}"
    assert check_paystack(one, now=t) == "paystack-signature"
    old, new = paystack_v1("whsec_old", t), paystack_v1(PAYSTACK_SIGNING, t)
    rotating = f"t={t},v1=whk_old:{old},v1=whk_new:{new}"
    assert check_paystack(rotating, now=t + 299) == "paystack-signature"
    with pytest.raises(SignatureError, match="outside the tolerance"):
        check_paystack(one, now=t + 301)
