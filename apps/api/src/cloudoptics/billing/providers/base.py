"""What a payment provider plug-in is (ADR-032 section 2), on the pattern of the cloud provider
plug-ins (ADR-018): a frozen record naming the provider and the capabilities it has, each a
small Protocol, registered by name and found through ``billing.providers.registry``.

Everything a capability returns was read from the provider's own API by our server with our
secret key (a *reading*), never taken from a webhook body: the body only says which object to
read. Readings carry no personal data: no names, emails, card details or addresses.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import Literal, Protocol

from cloudoptics.billing.catalogue import Currency, Interval, Price, ProviderName
from cloudoptics.billing.state import ProviderStatus

InvoiceStatus = Literal["draft", "open", "paid", "uncollectible", "void", "failed"]
CheckoutStatus = Literal["open", "paid", "complete", "expired", "failed"]


class ProviderError(Exception):
    """A provider call failed. The message holds our words, the HTTP status, the provider's
    error code or type and the name of the parameter the error is about, each of those two only
    with a name's shape (``http.NAME``): never a key, a request body, a provider's message or
    personal data. It is not ``OwnWords``: a log line names it by its class
    (``platform/logs.py``); ``http.call`` logs the status, code and parameter itself."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry: bool = True,
        code: str = "",
        param: str = "",
        undone: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        #: Worth trying again later (network, 429, 5xx); a 4xx answer is not.
        self.retry = retry
        #: The provider's error code or type (Stripe ``error.code``), when it gave one.
        self.code = code
        #: The parameter the error is about (Stripe ``error.param``, "If the error is
        #: parameter-specific, the parameter related to the error"), when it gave one: a name
        #: such as ``expires_at``, never a value (STRIPE-ERROR-PARAM, 1 Jan 2027).
        self.param = param
        #: A Paystack plan change that failed after disabling the old subscription: whether the
        #: old one was enabled again (``None``: no enable was tried, which does not say whether
        #: the old one was disabled: the caller reads it again, PR #228 review round 2, R2).
        self.undone = undone


class RefusedReadingError(ProviderError):
    """The provider's own object is not one we can act on: live mode, an unknown price, a price
    whose amount or currency is not the catalogue's, more than one item. Nothing changes and the
    refusal is audited (tampering with an amount or a plan, OWASP ASVS 5.0 2.2.3 and 2.3.1)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retry=False)


class CheckoutTooLateError(ProviderError):
    """A checkout reached the provider too late for the expiry its creation time fixes (Stripe
    refuses an ``expires_at`` less than 30 minutes ahead). Nothing was sent. Its idempotency key
    is never sent again, with these parameters or others: the caller starts a new checkout, with
    a new id and so a new key (STRIPE-IDEM, 1 Jan 2027). ``late`` is how many seconds past the
    last moment it could be sent (a number for the log line, never customer data)."""

    def __init__(self, message: str, *, late: float) -> None:
        super().__init__(message, retry=False, code="checkout_too_late")
        self.late = late


@dataclass(frozen=True)
class RecordAge:
    """How old a record is, on one clock. ``seconds`` is the database's
    ``clock_timestamp() - created_at`` (the database's clock at both ends), read at ``read_at``
    (``time.monotonic()``); from then on it ages by the monotonic clock. No wall clock of ours
    enters it, so our host's clock running ahead of or behind the database's changes nothing
    (STRIPE-IDEM review S1, 1 Jan 2027).

    What it does not count: time the app's machine is suspended. On Linux ``time.monotonic()``
    is ``CLOCK_MONOTONIC``, and only ``CLOCK_BOOTTIME`` "also includes any time that the system
    is suspended" (Python 3.13 ``time``, read 1 Jan 2027). A pause of more than about 30 s
    between the age read and the send could let a late checkout through; Stripe then refuses
    its ``expires_at`` (400, before it runs, so nothing is saved under the key), the checkout is
    closed as failed and the customer gets a 502. Nothing is sent twice and no wrong state is
    kept (review round 1, R1-N2: a note, not a change)."""

    seconds: float
    read_at: float

    @classmethod
    def read(cls, seconds: float) -> RecordAge:
        """The age the database just answered, as of now on the monotonic clock."""
        return cls(seconds, monotonic())

    def now(self) -> float:
        """The record's age now, in seconds."""
        return self.seconds + (monotonic() - self.read_at)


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
    #: Past due: when the provider says the payment failed (Stripe: the start of the period
    #: the unpaid renewal is for; Paystack: the most recent invoice's creation).
    due_since: datetime | None = None
    #: Paystack: when the subscription was created (a payment binds only one created after it).
    created_at: datetime | None = None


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
    #: The plan it subscribes to, when the provider says (Paystack's ``plan_object``).
    price_ref: str | None = None
    #: When it was paid, when the provider says (Paystack's ``paid_at``; Verify Transaction,
    #: read 31 Dec 2026): a lapsed checkout's 72 hours run from it when it is later than the
    #: lapse (PR #228 review round 8).
    paid_at: datetime | None = None


@dataclass(frozen=True)
class Reading:
    subscription: SubscriptionReading | None = None
    invoice: InvoiceReading | None = None
    checkout: CheckoutReading | None = None
    #: Paystack: a paid checkout's payer's live subscriptions created at or after the payment,
    #: oldest first. Paystack creates the subscription after the charge and keeps one customer
    #: per email, so the service binds the first one on the checkout's plan that no other
    #: workspace holds (review round 1, B1); none yet means the payment waits for it.
    candidates: tuple[SubscriptionReading, ...] = ()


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
    #: When our checkout record was created (its row's ``created_at``). A request sent under an
    #: idempotency key must be the same on every retry, so whatever a provider derives from time
    #: (Stripe's ``expires_at``) comes from this, never from the clock (STRIPE-IDEM). It is the
    #: database's ``now()``: the start of the transaction that made the record. Time zone aware.
    created_at: datetime
    #: How old the record is, measured on the database's clock and then the monotonic one: what
    #: decides whether the checkout can still be sent (Stripe's ``CheckoutTooLateError``).
    age: RecordAge


@dataclass(frozen=True)
class CheckoutStarted:
    session_ref: str
    #: The provider's hosted page (checked to be the provider's own https host).
    url: str
    #: When the provider stops taking payment for it (Stripe's ``expires_at``); ``None`` when
    #: the provider has no expiry (Paystack).
    expires_at: datetime | None = None


@dataclass(frozen=True)
class PlanChange:
    """What a plan change did: applied now (``reading``), or scheduled for ``starts_at``
    as a new subscription (``scheduled_ref``)."""

    reading: SubscriptionReading | None
    scheduled_ref: str | None = None
    starts_at: datetime | None = None
    #: Paystack: ``scheduled_ref`` is one found that this change already made (a retry, or a
    #: create whose answer was lost), not one it created just now.
    reused: bool = False


@dataclass(frozen=True)
class PlanPreview:
    """What a plan change will charge now (minor units: Stripe's proration lines; zero when the
    change waits for the period end), and the proration date to make the change with."""

    amount_minor: int
    currency: Currency
    proration_date: int | None = None


#: What ending a subscription found: ended now, or already not charging again.
Ended = Literal["ended", "already_ended"]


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

    async def expire(self, session_ref: str, *, attempt: int) -> CheckoutStatus:
        """Stop the provider taking payment for a checkout; its status after. ``attempt`` is
        the outbox's count of tries at this call (1 for the first): a retry must never get back
        an answer the provider saved for an earlier try (STRIPE-EXPIRE-5XX)."""
        ...


class Subscriptions(Protocol):
    async def fetch(self, subscription_ref: str) -> SubscriptionReading: ...

    async def preview(
        self, current: SubscriptionReading, price: Price, *, upgrade: bool
    ) -> PlanPreview: ...

    async def change(
        self,
        current: SubscriptionReading,
        price: Price,
        *,
        upgrade: bool,
        key: str,
        proration_date: int | None = None,
        since: datetime | None = None,
        final: bool = False,
        starts_at: datetime | None = None,
        exclude: Collection[str] = (),
    ) -> PlanChange: ...

    async def made_by_change(
        self, customer_ref: str, price: Price, starts: datetime, since: datetime
    ) -> list[SubscriptionReading]:
        """Every subscription a plan change made as a new subscription (Paystack): the
        customer's, on ``price``, starting at ``starts`` and created since ``since``, oldest
        first. Raises ``ProviderError`` when the provider does not answer."""
        ...

    async def end(self, subscription_ref: str) -> Ended:
        """Stop the subscription charging again, now (a duplicate, or a deleted workspace's)."""
        ...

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
    #: The hosts its hosted checkout pages live on.
    checkout_hosts: frozenset[str]
