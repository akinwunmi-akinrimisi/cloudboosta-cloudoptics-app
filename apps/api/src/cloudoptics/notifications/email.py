"""Sending email through Postmark (docs/11c I6).

``get_mailer()`` returns the Postmark sender when a server token is configured, otherwise
one that only logs, so local runs and tests never send. Tests swap in a fake with
``set_mailer``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Literal, Protocol

import httpx

from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

POSTMARK_URL = "https://api.postmarkapp.com/email"
#: The longest a request waits for one email (``send_now``), the whole send included: httpx's
#: own timeouts apply to each step (connect, write, each read) and so bound no total (ADR-029
#: §8). Postmark answers in well under a second.
SEND_TIMEOUT_S = 8.0
#: httpx's limits for the production client (httpx, "Timeouts", read 31 Dec 2026): 10 s for
#: each write and read; 2 s to connect ("until a socket connection to the requested host is
#: established"; past it, ``ConnectTimeout``) and 2 s to get a connection from the pool
#: (``PoolTimeout``). httpcore (1.0.9, the locked version) gives the connect limit twice: to
#: the TCP connect, DNS lookup included, and again to the TLS handshake
#: (``_async/connection.py`` lines 108, 124 and 150-156). So the longest wait before a
#: refusal is 2 x connect + pool = 6 s, inside ``SEND_TIMEOUT_S`` with 2 s to spare: a
#: connection that hangs ends as httpx's "not connected", which is certain (nothing was sent),
#: and not as our own time limit, which ``attempt`` must read as "unknown". Every email gets
#: these limits; the others (sent with ``deliver``, or by calling the mailer) get the same
#: ``EmailError`` on a hang, only sooner, and keep their own retries.
TIMEOUT = httpx.Timeout(10.0, connect=2.0, pool=2.0)
#: One TLS context for every Postmark connection, made once when this module loads, so no
#: send loads the certificate bundle inside ``SEND_TIMEOUT_S`` (each new client otherwise makes
#: its own). ``httpx.create_ssl_context()`` is what httpx makes for ``verify=True`` (httpx
#: 0.29.0, ``_transports/default.py:297``): the certifi bundle, or ``SSL_CERT_FILE`` /
#: ``SSL_CERT_DIR`` when set. Passing a context as ``verify=`` is the documented form (httpx,
#: "SSL", read 31 Dec 2026: ``client = httpx.Client(verify=ctx)``, "This SSL context is
#: equivalent to the default `verify=True`"), and one context serves many connections (Python,
#: ``ssl``, read 31 Dec 2026: "SSLContext is designed to be shared and used by multiple
#: connections. Thus, it is thread-safe as long as it is not reconfigured after being used by a
#: connection"). httpcore sets its ALPN list at each connection; this client never asks for
#: HTTP/2, so that is ``["http/1.1"]`` every time.
SSL_CONTEXT = httpx.create_ssl_context()

#: What became of one email (``attempt``): Postmark accepted it; it definitely did not (a send
#: again cannot make two); Postmark refuses the address itself (``INACTIVE_RECIPIENT``); or
#: nobody knows (a send again could make two).
Outcome = Literal["sent", "failed", "inactive", "unknown"]
#: The HTTP statuses Postmark documents as refusing the request, so nothing was sent (Postmark,
#: "API overview", HTTP response codes, read 31 Dec 2026): 401 no or wrong token, 404 no such
#: resource, 413 over the size limit, 415 missing headers, 422 a bad request (with an
#: ``ErrorCode``, such as 300 invalid request or 406 inactive recipient), 429 too fast. Postmark
#: documents no idempotency key ("What is an idempotency key?", updated 2 Dec 2026), so a send
#: again after any other answer could deliver a second copy.
REFUSED_STATUSES = frozenset({401, 404, 413, 415, 422, 429})
#: 503 with this ``ErrorCode``: "The Postmark API is offline for maintenance" (the same page).
#: A 500 is not a refusal: "In most cases the message is lost", so not in every case.
MAINTENANCE = 100
#: 422 with this ``ErrorCode``: "Inactive recipient" (the same page): an address Postmark
#: suppressed after "a hard bounce, a spam complaint, or a manual suppression" (Postmark,
#: "Templates API", batch example), until someone reactivates it in Postmark ("An address has
#: been marked as inactive. How can I reactivate it?", updated 2 Dec 2026). Sending again
#: changes nothing until then.
INACTIVE_RECIPIENT = 406
#: No connection was made, so no byte of the request was sent (httpx, "Exceptions": "Failed to
#: establish a connection", "Timed out while connecting to the host", "Timed out waiting to
#: acquire a connection from the pool"). A read or write error, or a read timeout, may come
#: after Postmark had the whole request.
NOT_CONNECTED = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


@dataclass(frozen=True)
class Email:
    to: list[str]
    subject: str
    text: str
    html: str
    tag: str
    #: Ask Postmark not to rewrite this email's links for click tracking (``TrackLinks``
    #: ``None``; Postmark, "Tracking links", read 30 Dec 2026: off unless a server turns it
    #: on). For emails whose links carry a token (the weekly review, ADR-038).
    links_untracked: bool = False


class EmailError(Exception):
    """The mailer did not send it. ``refused``: certainly not (a documented refusal, or no
    connection made); otherwise Postmark may have accepted it before the error. ``code``:
    Postmark's ``ErrorCode``, when it gave one."""

    def __init__(self, message: str, *, refused: bool = False, code: int | None = None) -> None:
        super().__init__(message)
        self.refused = refused
        self.code = code


class Mailer(Protocol):
    async def send(self, email: Email) -> None: ...


class LogMailer:
    """No token configured: write the email to the log instead of sending it."""

    async def send(self, email: Email) -> None:
        log.info(
            "email not sent (no Postmark token): %s to %d recipients", email.tag, len(email.to)
        )


class PostmarkMailer:
    def __init__(self, token: str, sender: str, client: httpx.AsyncClient | None = None) -> None:
        self.token = token
        self.sender = sender
        self.client = client

    async def send(self, email: Email) -> None:
        body = {
            "From": self.sender,
            "To": ", ".join(email.to),
            "Subject": email.subject,
            "TextBody": email.text,
            "HtmlBody": email.html,
            "Tag": email.tag,
            "MessageStream": "outbound",
        }
        if email.links_untracked:
            body["TrackLinks"] = "None"
        headers = {"Accept": "application/json", "X-Postmark-Server-Token": self.token}
        try:
            if self.client is not None:
                response = await self.client.post(POSTMARK_URL, json=body, headers=headers)
            else:
                async with httpx.AsyncClient(timeout=TIMEOUT, verify=SSL_CONTEXT) as client:
                    response = await client.post(POSTMARK_URL, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise EmailError(
                f"postmark_unreachable: {type(exc).__name__}",
                refused=isinstance(exc, NOT_CONNECTED),
            ) from exc
        if response.status_code != 200:
            code = None
            try:
                detail = response.json()
                code = detail.get("ErrorCode") if isinstance(detail, dict) else None
                message = (
                    f"{code}: {detail.get('Message')}" if isinstance(detail, dict) else str(detail)
                )
            except ValueError:
                message = response.text[:200]
            status = response.status_code
            refused = status in REFUSED_STATUSES or (status == 503 and code == MAINTENANCE)
            raise EmailError(
                f"postmark_{status}: {message}",
                refused=refused,
                code=code if isinstance(code, int) else None,
            )


async def _send(email: Email) -> Exception | None:
    """Send one email within ``SEND_TIMEOUT_S``; the error, if any. Cancellation is not caught."""
    try:
        async with asyncio.timeout(SEND_TIMEOUT_S):
            await get_mailer().send(email)
    except Exception as exc:  # the caller says what it means; never a 500
        return exc
    return None


def _error(exc: Exception) -> str:
    """For the email log: the mailer's own words for an ``EmailError``, else the type."""
    return str(exc) if isinstance(exc, EmailError) else type(exc).__name__


def reason(exc: BaseException) -> str:
    """What a failed send is logged as: the exception's type, and Postmark's ``ErrorCode`` when
    it gave one (``EmailError (ErrorCode 406)``). Never the exception's words: Postmark's
    message can name the address (its 406 answer lists the inactive addresses it found)."""
    code = exc.code if isinstance(exc, EmailError) else None
    return type(exc).__name__ if code is None else f"{type(exc).__name__} (ErrorCode {code})"


async def deliver(email: Email, *, what: str, ref: object) -> tuple[str, str | None]:
    """Send one email with no database connection held (ADR-029 §8), within
    ``SEND_TIMEOUT_S``: ``("sent", None)``, or ``("failed", error)`` for the email log (the
    mailer's own words for an ``EmailError``, else the exception's type). Any failure is
    "failed"; an email that anything may send again uses ``attempt`` (``notifications.once``).
    Never raises; the log line, ``<what> email <ref> not sent: <type>``, has the exception's
    type and Postmark's ``ErrorCode`` only (``reason``: its message can hold an address, and
    Postmark's words) and no traceback."""
    exc = await _send(email)
    if exc is None:
        return "sent", None
    log.warning("%s email %s not sent: %s", what, ref, reason(exc))
    return "failed", _error(exc)


async def attempt(email: Email, *, what: str, ref: object) -> tuple[Outcome, str | None]:
    """``deliver`` for an email that must never go twice (``notifications.once``: the weekly
    review and digest, and every email a later run or a job's retry may try again; ADR-038 §1
    and §8):
    "failed" only when Postmark certainly did not accept it (``EmailError.refused``: a
    documented refusal, or no connection made), so it can be sent again; "inactive" when the
    refusal is the address itself (``INACTIVE_RECIPIENT``), which a send again cannot change;
    "unknown" when it may have accepted it (our time limit, a read timeout, a connection lost
    after the request was written, a 500, an answer Postmark does not document), so it must
    not be sent again. The same log rules as ``deliver``."""
    exc = await _send(email)
    if exc is None:
        return "sent", None
    if isinstance(exc, EmailError) and exc.refused:
        log.warning("%s email %s not sent: %s", what, ref, reason(exc))
        return ("inactive" if exc.code == INACTIVE_RECIPIENT else "failed"), _error(exc)
    log.warning(
        "%s email %s: no clear answer (%s), so it may have been sent; it is not sent again",
        what,
        ref,
        reason(exc),
    )
    return "unknown", _error(exc)


async def send_now(email: Email, *, what: str, ref: object) -> bool:
    """Send one email while a person waits, after the request gave its database connection
    back (ADR-029 §8): True when the mailer accepted it (``deliver``)."""
    return (await deliver(email, what=what, ref=ref))[0] == "sent"


_mailer: Mailer | None = None


def get_mailer() -> Mailer:
    if _mailer is not None:
        return _mailer
    settings = get_settings()
    if settings.postmark_server_token:
        return PostmarkMailer(settings.postmark_server_token, settings.email_from)
    return LogMailer()


def set_mailer(mailer: Mailer | None) -> None:
    """Swap the mailer (tests use fakes)."""
    global _mailer
    _mailer = mailer
