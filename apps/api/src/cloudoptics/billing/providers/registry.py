"""The payment provider registry (ADR-032 section 2), as the cloud one (ADR-018): built-ins are
imported on first use; tests may register a plug-in and ``unregister`` it again."""

from __future__ import annotations

import importlib

from cloudoptics.billing.catalogue import PROVIDER_FOR, ProviderName
from cloudoptics.billing.providers.base import PaymentProvider

_REGISTRY: dict[str, PaymentProvider] = {}
_BUILTINS_LOADED = False

#: The built-in plug-ins (module with a ``build()``).
_BUILTINS: dict[ProviderName, str] = {
    "stripe": "cloudoptics.billing.providers.stripe",
    "paystack": "cloudoptics.billing.providers.paystack",
}


class UnknownProviderError(LookupError):
    """No payment plug-in is registered under this name."""


def register(provider: PaymentProvider) -> PaymentProvider:
    if provider.name not in _BUILTINS:
        raise ValueError(f"{provider.name!r} is not a payment provider")
    _REGISTRY[provider.name] = provider
    return provider


def _build(name: ProviderName) -> PaymentProvider:
    built: PaymentProvider = importlib.import_module(_BUILTINS[name]).build()
    return built


def unregister(name: ProviderName) -> None:
    """Tests only: remove a plug-in registered for the test; the built-in one comes back."""
    _REGISTRY.pop(name, None)
    if _BUILTINS_LOADED:
        register(_build(name))


def _load_builtins() -> None:
    global _BUILTINS_LOADED
    if not _BUILTINS_LOADED:
        _BUILTINS_LOADED = True
        for name in _BUILTINS:
            register(_build(name))


def get(name: str) -> PaymentProvider:
    _load_builtins()
    try:
        return _REGISTRY[name]
    except KeyError:
        raise UnknownProviderError(name) from None


def for_currency(currency: str) -> PaymentProvider:
    """PRD section 7: Paystack takes naira; Stripe takes US dollars and pounds."""
    return get(PROVIDER_FOR[currency])  # type: ignore[index]
