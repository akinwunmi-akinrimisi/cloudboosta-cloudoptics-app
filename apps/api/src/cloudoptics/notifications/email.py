"""Sending email through Postmark (docs/11c I6).

``get_mailer()`` returns the Postmark sender when a server token is configured, otherwise
one that only logs, so local runs and tests never send. Tests swap in a fake with
``set_mailer``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Protocol

import httpx

from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

POSTMARK_URL = "https://api.postmarkapp.com/email"
#: The longest a request waits for one email (``send_now``), the whole send included: httpx's
#: own timeout (10 s) applies to each step (connect, write, each read) and so bounds no total
#: (ADR-029 §8). Postmark answers in well under a second.
SEND_TIMEOUT_S = 8.0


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
    pass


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
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.post(POSTMARK_URL, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise EmailError(f"postmark_unreachable: {type(exc).__name__}") from exc
        if response.status_code != 200:
            try:
                detail = response.json()
                message = f"{detail.get('ErrorCode')}: {detail.get('Message')}"
            except ValueError:
                message = response.text[:200]
            raise EmailError(f"postmark_{response.status_code}: {message}")


async def deliver(email: Email, *, what: str, ref: object) -> tuple[str, str | None]:
    """Send one email with no database connection held (ADR-029 §8), within
    ``SEND_TIMEOUT_S``: ``("sent", None)``, or ``("failed", error)`` for the email log (the
    mailer's own words for an ``EmailError``, else the exception's type). Never raises; the
    log line, ``<what> email <ref> not sent: <type>``, has the exception's type only (its
    message can hold an address, and Postmark's words) and no traceback."""
    try:
        async with asyncio.timeout(SEND_TIMEOUT_S):
            await get_mailer().send(email)
    except Exception as exc:  # any failure is "not sent": the answer says so, never a 500
        log.warning("%s email %s not sent: %s", what, ref, type(exc).__name__)
        return "failed", str(exc) if isinstance(exc, EmailError) else type(exc).__name__
    return "sent", None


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
