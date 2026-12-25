"""What a payment provider plug-in is (ADR-032 section 2), on the pattern of the cloud provider
plug-ins (ADR-018): a frozen record naming the provider and the capabilities it has, each a
small Protocol, registered by name and found through ``billing.providers.registry``.

Everything a capability returns was read from the provider's own API by our server with our
secret key (a *reading*), never taken from a webhook body: the body only says which object to
read. Readings carry no personal data: no names, emails, card details or addresses.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from cloudoptics.billing.catalogue import Currency, Interval, Price, ProviderName
from cloudoptics.billing.state import ProviderStatus

InvoiceStatus = Literal["draft", "open", "paid", "uncollectible", "void", "failed"]
CheckoutStatus = Literal["open", "paid", "complete", "expired", "failed"]


class ProviderError(Exception):
    """A provider call failed. The message holds the HTTP status and the provider's error code
    or type only: never a key, a request body or personal data."""

    def __init__(self, message: str, *, status: int | None = None, retry: bool = True) -> None:
        super().__init__(message)
        self.status = status
        #: Worth trying again later (network, 429, 5xx); a 4xx answer is not.
        self.retry = retry


class RefusedReadingError(ProviderError):
    """The provider's own object is not one we can act on: live mode, an unknown price, a price
    whose amount or currency is not the catalogue's, more than one item. Nothing changes and the
    refusal is audited (tampering with an amount or a plan, OWASP ASVS 5.0 2.2.3 and 2.3.1)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retry=False)


@dataclass(frozen=True)
class WebhookEvent:
    """A verified webhook, reduced to what the inbox stores."""

    provider: ProviderName
    #: Stripe: the event id. Paystack sends no id; the SHA-256 of the raw body (retries and
    #: resends carry the same body, signed again with a new timestamp).
    dedup_key: str
    event_type: str
    #: The object to read from the provider: Stripe's event id; Paystack's transaction
    #: reference (``charge.success``) or subscription code (the subscription and invoice events).
    object_ref: str


@dataclass(frozen=True)
class SubscriptionReading:
    subscription_ref: str
    customer_ref: str
    status: ProviderStatus
    cancel_at_period_end: bool
    #: When the period already paid for ends (Paystack: the next payment date).
    period_end: datetime | None
    #: The catalogue price the provider's own price or plan matches.
    price: Price
    #: Stripe: the subscription item to change; Paystack: the email token that disables it.
    item_ref: str | None
    as_of: datetime


@dataclass(frozen=True)
class InvoiceReading:
    ref: str
    number: str | None
    status: InvoiceStatus
    currency: Currency
    amount_due_minor: int
    amount_paid_minor: int
    period_start: datetime | None
    period_end: datetime | None
    issued_at: datetime
    subscription_ref: str | None
    customer_ref: str | None


@dataclass(frozen=True)
class CheckoutReading:
    """A hosted checkout we started, as the provider sees it now."""

    #: Our checkout id (Stripe ``client_reference_id``; Paystack: from our reference).
    checkout_id: str
    #: Stripe ``cs_`` id; Paystack: the transaction reference.
    session_ref: str
    status: CheckoutStatus
    currency: Currency
    #: What was charged or is due, in minor units (checked against the catalogue price).
    amount_minor: int | None
    customer_ref: str | None
    subscription_ref: str | None


@dataclass(frozen=True)
class Reading:
    subscription: SubscriptionReading | None = None
    invoice: InvoiceReading | None = None
    checkout: CheckoutReading | None = None


@dataclass(frozen=True)
class CheckoutRequest:
    checkout_id: str
    tenant_id: str
    price: Price
    #: Paystack needs the payer's email to start a transaction; Stripe collects it itself, so
    #: none is sent there.
    email: str | None
    customer_ref: str | None
    success_url: str
    cancel_url: str


@dataclass(frozen=True)
class CheckoutStarted:
    session_ref: str
    #: The provider's hosted page (checked to be the provider's own https host).
    url: str


@dataclass(frozen=True)
class PlanChange:
    """What a plan change did: applied now (``reading``), or scheduled for ``starts_at``
    as a new subscription (``scheduled_ref``)."""

    reading: SubscriptionReading | None
    scheduled_ref: str | None = None
    starts_at: datetime | None = None


class Webhooks(Protocol):
    def verify(self, headers: Mapping[str, str], body: bytes, now: int) -> WebhookEvent:
        """Check the signature on the raw body; raise ``SignatureError`` when it fails."""
        ...

    async def read(self, event: WebhookEvent) -> Reading:
        """Read, from the provider's API, the objects the event is about."""
        ...


class Checkout(Protocol):
    async def start(self, request: CheckoutRequest) -> CheckoutStarted: ...

    async def read(self, session_ref: str, checkout_id: str) -> Reading: ...


class Subscriptions(Protocol):
    async def fetch(self, subscription_ref: str) -> SubscriptionReading: ...

    async def change(
        self, current: SubscriptionReading, price: Price, *, upgrade: bool, key: str
    ) -> PlanChange: ...

    async def cancel(self, current: SubscriptionReading, *, key: str) -> SubscriptionReading: ...

    async def resume(self, current: SubscriptionReading, *, key: str) -> SubscriptionReading: ...


@dataclass(frozen=True)
class PaymentProvider:
    name: ProviderName
    currencies: tuple[Currency, ...]
    #: The plan intervals the provider bills here.
    intervals: tuple[Interval, ...]
    webhooks: Webhooks
    checkout: Checkout
    subscriptions: Subscriptions
    #: The addresses the provider sends webhooks from (its published list).
    webhook_ips: frozenset[str]
    #: The hosts its hosted checkout pages live on.
    checkout_hosts: frozenset[str]
