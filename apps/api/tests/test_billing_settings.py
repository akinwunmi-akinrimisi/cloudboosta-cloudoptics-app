"""Billing settings (ADR-032 section 7): off by default, test-mode keys only, webhook secrets
separate from API keys, never shown, and staging or production refuse to run billing on
placeholder prices or without its secrets."""

from __future__ import annotations

import base64
import json
import secrets

import pytest
from pydantic import ValidationError

from cloudoptics.billing import catalogue
from cloudoptics.platform.settings import Settings

STRIPE_KEY = "sk_test_" + "a" * 24
STRIPE_HOOK = "whsec_" + "b" * 32
PAYSTACK_KEY = "sk_test_" + "c" * 40
PAYSTACK_HOOK = "whsec_" + "d" * 32


def real_catalogue() -> str:
    doc = json.loads(catalogue.PLACEHOLDER_FILE.read_text("utf-8"))
    doc["placeholder"] = False
    return json.dumps(doc)


def deployed(env: str = "staging", **values: object) -> Settings:
    return Settings(
        environment=env,  # type: ignore[arg-type]
        auth_mode="oidc",
        jobs_mode="queue",
        local_data_key=base64.b64encode(secrets.token_bytes(32)).decode(),
        **values,  # type: ignore[arg-type]
    )


def billing_on(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "billing_enabled": True,
        "billing_catalogue_json": real_catalogue(),
        "billing_stripe_secret_key": STRIPE_KEY,
        "billing_stripe_webhook_secret": STRIPE_HOOK,
        "billing_paystack_secret_key": PAYSTACK_KEY,
        "billing_paystack_webhook_secret": PAYSTACK_HOOK,
        "platform_admin_emails": "billing-staff@cloudoptics.test",
    }
    values.update(overrides)
    return values


def test_billing_is_off_by_default() -> None:
    s = Settings()
    assert s.billing_enabled is False
    assert s.billing_stripe_secret_key.get_secret_value() == ""
    assert s.billing_paystack_secret_key.get_secret_value() == ""


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("billing_stripe_secret_key", "sk_live_" + "a" * 24),
        ("billing_stripe_secret_key", "rk_live_" + "a" * 24),
        ("billing_stripe_secret_key", "pk_test_" + "a" * 24),  # a publishable key
        ("billing_stripe_secret_key", "whsec_" + "a" * 24),  # a webhook secret as the API key
        ("billing_paystack_secret_key", "sk_live_" + "a" * 40),
        ("billing_paystack_secret_key", "pk_test_" + "a" * 40),
        ("billing_stripe_webhook_secret", STRIPE_KEY),  # the API key as the webhook secret
        ("billing_paystack_webhook_secret", PAYSTACK_KEY),
    ],
)
def test_only_test_mode_keys_and_whsec_webhook_secrets_are_accepted(field: str, value: str) -> None:
    with pytest.raises(ValidationError) as caught:
        Settings(**{field: value})  # type: ignore[arg-type]
    assert value not in str(caught.value)  # the refusal never echoes the secret


def test_test_mode_keys_are_accepted() -> None:
    s = Settings(**billing_on())  # type: ignore[arg-type]
    assert s.billing_stripe_secret_key.get_secret_value() == STRIPE_KEY
    assert Settings(billing_stripe_secret_key="rk_test_" + "x" * 24)  # a restricted key


def test_secrets_never_show_in_repr_or_dump() -> None:
    s = Settings(**billing_on())  # type: ignore[arg-type]
    shown = repr(s) + str(s.model_dump())
    for secret in (STRIPE_KEY, STRIPE_HOOK, PAYSTACK_KEY, PAYSTACK_HOOK):
        assert secret not in shown


@pytest.mark.parametrize("env", ["staging", "production"])
def test_deployed_billing_on_with_everything_set_is_accepted(env: str) -> None:
    assert deployed(env, **billing_on()).billing_enabled


@pytest.mark.parametrize("env", ["staging", "production"])
def test_deployed_billing_refuses_placeholder_prices(env: str) -> None:
    with pytest.raises(ValidationError, match="placeholder"):
        deployed(env, **billing_on(billing_catalogue_json=""))


@pytest.mark.parametrize(
    "missing",
    [
        "billing_stripe_secret_key",
        "billing_stripe_webhook_secret",
        "billing_paystack_secret_key",
    ],
)
def test_deployed_billing_refuses_a_missing_secret(missing: str) -> None:
    with pytest.raises(ValidationError, match=missing.upper()):
        deployed(**billing_on(**{missing: ""}))


@pytest.mark.parametrize("env", ["staging", "production"])
def test_deployed_billing_runs_without_a_paystack_signing_secret(env: str) -> None:
    """Review round 6: Paystack signs every webhook with the secret key (the legacy
    ``x-paystack-signature``) while the integration has one, and with a ``whsec_`` signing
    secret (``Paystack-Signature``) only once one is made on the dashboard (docs-v2 Webhooks;
    Paystack Support, "Restricted API keys and webhook signing secrets"; read 31 Dec 2026).
    The signing secret is optional: without it webhooks are checked with the secret key, which
    billing needs anyway; with it, only the timestamped header is accepted."""
    s = deployed(env, **billing_on(billing_paystack_webhook_secret=""))
    assert s.billing_enabled and s.billing_problems() == []
    assert deployed(env, **billing_on()).billing_paystack_webhook_secret.get_secret_value()


@pytest.mark.parametrize("env", ["staging", "production"])
@pytest.mark.parametrize("admins", ["", " , "])
def test_deployed_billing_refuses_no_staff_address_for_its_alerts(env: str, admins: str) -> None:
    """Review round 2, R3: every safety net (a late or duplicate payment, a refused amount, a
    deleted workspace charged, a change not undone) ends in an email to staff, so billing on
    without CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is refused, as a missing secret is."""
    with pytest.raises(ValidationError, match="CLOUDOPTICS_PLATFORM_ADMIN_EMAILS"):
        deployed(env, **billing_on(platform_admin_emails=admins))
    assert deployed(env, **billing_on(platform_admin_emails="ops@cloudoptics.test"))


def test_deployed_billing_refuses_a_broken_catalogue() -> None:
    with pytest.raises(ValidationError, match="catalogue"):
        deployed(**billing_on(billing_catalogue_json="{"))


def test_deployed_with_billing_off_needs_nothing() -> None:
    assert not deployed().billing_enabled


def test_design_partners_are_workspace_ids() -> None:
    s = Settings(
        billing_design_partners="11111111-1111-1111-1111-111111111111, "
        "22222222-2222-2222-2222-222222222222"
    )
    assert len(s.design_partner_ids) == 2
    with pytest.raises(ValidationError):
        Settings(billing_design_partners="not-a-uuid")
    with pytest.raises(ValidationError):
        Settings(billing_design_partner_until="next year")
    assert Settings(billing_design_partner_until="2027-06-30").billing_design_partner_until
