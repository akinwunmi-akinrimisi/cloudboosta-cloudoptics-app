"""Staff are emailed when our own AWS access fails (OURSIDE-ALERT; docs/11g RB-34, ADR-029 §8).

Every AWS call starts from the broker's own credentials (ADR-007): an access key (``iam-user``)
or an IAM Roles Anywhere session. When they fail, every connection's checks fail at once, and
since 3a-HOLD-3 that decides nothing about any customer. This module is how staff hear of it.

What counts as ours (``classify``), and nothing else:

- a check of a connection that AWS refused at the AssumeRole with a code about the credentials
  that signed the call (``aws.OUR_CREDENTIALS``: ExpiredToken, InvalidClientTokenId,
  UnrecognizedClientException, IncompleteSignature, RequestExpired and the rest of STS's common
  credential errors), or because renewing the broker role's own session was refused
  (``BrokerRenewalError``); ``validation.CouldNotCheck.ours`` says which;
- any ``RolesAnywhereError`` (no session from IAM Roles Anywhere: certificate expired, refused,
  unreachable, no credentials in the answer);
- a KMS or other call on the broker's own session refused with one of those codes.

Never ours: a customer's role refusing us (AccessDenied is their answer, #236), one workspace
throttled or AWS "not now" (``aws.not_now``), or no answer at all (unreachable, timed out). Each
of those leaves no trace here.

``ourside.sweep`` runs every 15 minutes. It asks AWS who we are (STS GetCallerIdentity on the
broker's session: "No permissions are required to perform this operation", so only our own
credentials can make it fail, and it touches no customer) and records the outcome. The checks
record their refusals as they happen (``note``). Each row (``ourside_signal``) is the time, the
outcome, the kind, the call (hop) and AWS's code or the error's type: never a workspace,
connection, account, ARN or AWS's message.

The threshold (``failing``): refusals since the last working check of our credentials, the first
at least ``PERSIST`` (10 minutes) before the newest, and the newest at most ``FRESH`` (30
minutes) old. With a sweep every 15 minutes that is two sweeps in a row refused (10 minutes,
not 15, leaves room for a late sweep), or the checks refused for 10 minutes in between. One
refusal is not enough: a key rotation (RB-09), IAM's eventual consistency and a clock skew
(RequestExpired) each fail calls for a few minutes and then heal themselves, and an email
about something that has already healed asks staff to do nothing (Google SRE book, "Monitoring
Distributed Systems": "Every page should be actionable"). The number of workspaces does not
enter it: these codes are about our own signature and token, which no customer can cause, so
a second workspace adds no evidence, and a failure in the quiet hours between the 6-hourly
checks touches none. The cost: a failure that heals within about 10 to 25 minutes may send its
two emails, and one that heals in under about 10 is never emailed (the log still has it).

An incident opens once the threshold is met (at most one open: a partial unique index) and
ends only when the sweep's own check of our credentials works; no answer from AWS ends nothing.
Its emails go once to each staff address (``ourside_alert_recipients``), through the
email-once rules (``notifications.once``: claimed, then sent, then recorded; an unclear outcome
is never sent again, a certain refusal is tried again by the next run):

- ``failing``: while it is open: what failed, since when, the refusals by code and call, how
  many workspaces had a connection check fail since then (a count, from the job queue as RB-34
  A2 reads it), the credentials in use, and "see docs/11g RB-34";
- ``working``: once it ended, for a day: when it worked again and how many workspaces were
  touched. A new failure after that is a new incident, with its own emails.

With Roles Anywhere the certificate's expiry is watched too: one email at 7 days before it and
one at 1 day (the 1-day one only, when first seen within a day). An expired certificate sends
no third warning: CreateSession fails, which is the failing email.

Off (``ourside_alerts``, on by default): nothing is read, called, sent or written.
"""

from __future__ import annotations

import html
import logging
import re
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import procrastinate
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives import hashes
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.connectors.aws import (
    CHECK_CONFIG,
    OUR_CREDENTIALS,
    STACK_REGION,
    BrokerRenewalError,
)
from cloudoptics.connectors.rolesanywhere import RolesAnywhereError, load_certificates
from cloudoptics.connectors.validation import CouldNotCheck
from cloudoptics.notifications.email import Email, attempt
from cloudoptics.notifications.once import NOTE_AFTER, STATUS_AFTER
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import Settings, get_settings

log = logging.getLogger(__name__)

blueprint = procrastinate.Blueprint()

Kind = Literal["broker_credentials", "roles_anywhere"]
Probe = Literal["ok", "refused", "no_answer"]

#: Refusals must span this long, with no working check between, before staff are emailed.
PERSIST = timedelta(minutes=10)
#: ... and the newest of them be at most this old (no incident opened on old evidence alone).
FRESH = timedelta(minutes=30)
#: The "working again" email is due for this long after the incident ended (a send Postmark
#: certainly refused is tried again by each run meanwhile).
WORKING_FOR = timedelta(days=1)
#: Signals older than this are deleted by the job.
KEEP = timedelta(days=30)
#: The certificate warnings: days before it expires.
WARN_DAYS = (7, 1)
#: The sends stop after this many seconds, inside the job's time limit
#: (``platform.jobs.TASK_TIMEOUTS``, 5 minutes), so its audit row is always written.
SEND_BUDGET_S = 4 * 60

TAG = "ourside-alert"
FAILING_SUBJECT = "Our own AWS access is failing (RB-34)"
WORKING_SUBJECT = "Our own AWS access is working again (RB-34)"
CERTIFICATE_SUBJECTS = {
    7: "Roles Anywhere certificate expires within 7 days (RB-34)",
    1: "Roles Anywhere certificate expires within 1 day (RB-34)",
}
#: The hop of the sweep's own check, and of a Roles Anywhere or broker-role failure.
IDENTITY_HOP = "get_caller_identity"
SESSION_HOP = "create_session"
BROKER_HOP = "broker_role"
#: The job-queue tasks whose failures count the workspaces touched (RB-34 A2's).
CHECK_TASKS = ["connectors:connection.check", "connectors:connection.validate"]

# Literal statements only; values are always bound parameters.
SIGNAL = text(
    "INSERT INTO ourside_signal (id, at, outcome, kind, hop, code) "
    "VALUES (:id, COALESCE(CAST(:at AS timestamptz), now()), :outcome, :kind, :hop, :code)"
)
PRUNE = text("DELETE FROM ourside_signal WHERE at < :before")
OPEN = text("SELECT id, started_at FROM ourside_incident WHERE ended_at IS NULL FOR UPDATE")
END = text("UPDATE ourside_incident SET ended_at = GREATEST(:now, opened_at) WHERE id = :id")
TOUCHED = text("UPDATE ourside_incident SET workspaces = :n WHERE id = :id")
#: The refusals since the last working check of our credentials (all of them, if none worked).
SINCE_OK = text(
    "SELECT min(at) AS first, max(at) AS newest FROM ourside_signal "
    "WHERE outcome = 'refused' AND at <= :now AND at > COALESCE("
    "(SELECT max(at) FROM ourside_signal WHERE outcome = 'ok' AND at <= :now), '-infinity')"
)
NEWEST = text(
    "SELECT kind, hop, code FROM ourside_signal WHERE outcome = 'refused' AND at <= :now "
    "ORDER BY at DESC LIMIT 1"
)
OPEN_INCIDENT = text(
    "INSERT INTO ourside_incident (id, started_at, opened_at, kind, hop, code, workspaces) "
    "VALUES (:id, :started, GREATEST(:now, :started), :kind, :hop, :code, :n) "
    "ON CONFLICT ((true)) WHERE ended_at IS NULL DO NOTHING"
)
LATEST = text(
    "SELECT id, started_at, opened_at, ended_at, kind, hop, code, workspaces "
    "FROM ourside_incident ORDER BY opened_at DESC LIMIT 1"
)
CODES = text(
    "SELECT code, hop, count(*) AS n FROM ourside_signal "
    "WHERE outcome = 'refused' AND at >= :since AND at <= :until "
    "GROUP BY code, hop ORDER BY n DESC, code, hop LIMIT 10"
)
#: Workspaces with a connection check or validation that failed (or waits for its retry) since
#: ``since``: a count only, from the job queue (RB-34 A2), so nothing of theirs is kept here.
WORKSPACES = text(
    "SELECT count(DISTINCT j.args ->> 'tenant_id') FROM procrastinate_jobs j "
    "JOIN procrastinate_events e ON e.job_id = j.id "
    "WHERE j.task_name = ANY(CAST(:tasks AS text[])) "
    "AND e.type IN ('failed', 'deferred_for_retry') AND e.at >= :since"
)
#: Claimed when new, or after a send Postmark certainly refused (``notifications.once``).
CLAIM = text(
    "INSERT INTO staff_notification (id, dedupe_key, recipient, subject, status) "
    "VALUES (:id, :k, :to, :subject, 'sending') "
    "ON CONFLICT (dedupe_key, recipient) DO UPDATE SET subject = EXCLUDED.subject, "
    "status = 'sending', error = NULL, created_at = now() "
    "WHERE staff_notification.status = 'failed' RETURNING id"
)
RECORD = text(
    "UPDATE staff_notification SET status = :status, error = :error "
    "WHERE id = :id AND status = 'sending'"
)


@dataclass(frozen=True)
class Refusal:
    """AWS refusing our own access: the kind, the call refused and AWS's code (or the error's
    type, or Roles Anywhere's ``RolesAnywhereError.code``). Nothing else."""

    kind: Kind
    hop: str
    code: str


def _aws_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", "ClientError"))


def _clean_code(code: str) -> str:
    return re.sub(r"[^A-Za-z0-9 ._-]", "", code)[:64] or "Unknown"


def _hop(operation: str) -> str:
    """``GetCallerIdentity`` -> ``get_caller_identity``."""
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", operation).lower()
    return re.sub(r"[^a-z_]", "", snake)[:40] or "aws_call"


def classify(exc: BaseException, hop: str | None = None) -> Refusal | None:
    """Our own access refused, or None (the customer's answer, "not now", no answer at all).
    ``hop``: the call that raised it, when the caller knows (else the operation's name)."""
    if isinstance(exc, CouldNotCheck):
        return Refusal("broker_credentials", exc.ours, _clean_code(exc.code)) if exc.ours else None
    if isinstance(exc, RolesAnywhereError):
        return Refusal("roles_anywhere", SESSION_HOP, _clean_code(exc.code))
    if isinstance(exc, BrokerRenewalError):
        return Refusal("broker_credentials", BROKER_HOP, _clean_code(_aws_code(exc)))
    if isinstance(exc, ClientError) and _aws_code(exc) in OUR_CREDENTIALS:
        return Refusal(
            "broker_credentials", hop or _hop(exc.operation_name), _clean_code(_aws_code(exc))
        )
    return None


def _named(exc: BaseException) -> str:
    """What a failure is logged as: AWS's code or Roles Anywhere's, else the type."""
    if isinstance(exc, ClientError):
        return _aws_code(exc)
    if isinstance(exc, RolesAnywhereError):
        return exc.code
    return type(exc).__name__


def _signal(at: datetime | None, refusal: Refusal | None) -> dict[str, Any]:
    return {
        "id": uuid7(),
        "at": at,
        "outcome": "ok" if refusal is None else "refused",
        "kind": None if refusal is None else refusal.kind,
        "hop": IDENTITY_HOP if refusal is None else refusal.hop,
        "code": None if refusal is None else refusal.code,
    }


async def note(exc: BaseException) -> None:
    """Record a connection check's failure when it was our own access (``classify``), in a
    transaction of its own. Best effort: never raises, so the check fails as it would have
    (the queue retries it); the log names the error's type only."""
    try:
        refusal = classify(exc)
        if refusal is None:
            return
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(SIGNAL, _signal(None, refusal))
    except Exception as err:
        log.warning("our own AWS access: a refusal was not recorded: %s", type(err).__name__)


def _ask_aws() -> None:
    from cloudoptics.connectors.service import get_session_factory

    sts = get_session_factory().broker_client("sts", STACK_REGION, CHECK_CONFIG)
    sts.get_caller_identity()


async def probe() -> tuple[Probe, Refusal | None]:
    """The sweep's own check of our credentials: STS GetCallerIdentity on the broker's session
    (bounded by ``CHECK_CONFIG``), in a thread."""
    try:
        await run_in_threadpool(_ask_aws)
    except Exception as exc:
        refusal = classify(exc, IDENTITY_HOP)
        if refusal is None:
            log.warning(
                "our own AWS access: the check of our credentials got no answer: %s", _named(exc)
            )
            return "no_answer", None
        log.warning(
            "our own AWS access refused: %s at %s (%s)", refusal.code, refusal.hop, refusal.kind
        )
        return "refused", refusal
    return "ok", None


@dataclass(frozen=True)
class Certificate:
    expires: datetime
    #: The first 16 hex digits of its SHA-256 fingerprint: which certificate, never a secret.
    fingerprint: str


def _certificate(settings: Settings) -> Certificate | None:
    """The Roles Anywhere certificate in use, or None (``iam-user``, or none readable)."""
    if not settings.uses_roles_anywhere or not settings.roles_anywhere_certificate:
        return None
    try:
        cert = load_certificates(settings.roles_anywhere_certificate)[0]
    except Exception as exc:
        log.warning("our own AWS access: the certificate could not be read: %s", type(exc).__name__)
        return None
    return Certificate(cert.not_valid_after_utc, cert.fingerprint(hashes.SHA256()).hex()[:16])


def _utc(at: datetime) -> str:
    return f"{at.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def _credentials_line(certificate: Certificate | None, roles_anywhere: bool) -> str:
    if not roles_anywhere:
        return "Credentials in use: iam-user (access key)"
    if certificate is None:
        return "Credentials in use: roles-anywhere (certificate unreadable)"
    return f"Credentials in use: roles-anywhere (certificate expires {_utc(certificate.expires)})"


def _what_failed(kind: str, hop: str, code: str) -> str:
    what = (
        "IAM Roles Anywhere gave us no session"
        if kind == "roles_anywhere"
        else "our broker credentials were refused"
    )
    return f"{what} ({code} at {hop})"


@dataclass(frozen=True)
class Stage:
    """One email due, the same for every staff address: its key, subject, words, and what the
    audit row names."""

    name: str
    key: str
    subject: str
    lines: tuple[str, ...]
    target_type: str
    target_id: str
    audited: dict[str, Any]

    def email(self, to: str) -> Email:
        body = "".join(f"<p>{html.escape(line)}</p>" for line in self.lines)
        return Email(to=[to], subject=self.subject, text="\n".join(self.lines), html=body, tag=TAG)


def _failing(incident: Any, codes: Sequence[Any], credentials: str, environment: str) -> Stage:
    lines = (
        "Our own AWS access is failing: "
        + _what_failed(incident.kind, incident.hop, incident.code)
        + ".",
        f"Since: {_utc(incident.started_at)}",
        "Refusals since then, by code and call:",
        *(f"- {c.code} at {c.hop}: {c.n}" for c in codes),
        f"Workspaces with a connection check that failed since then: {incident.workspaces}",
        credentials,
        f"Environment: {environment}",
        "No customer's connection changes and no customer is told: their checks wait until "
        "ours work again.",
        "What to do: docs/11g RB-34 (Our own AWS access failing). One more email comes when a "
        "check of our credentials works again.",
    )
    return Stage(
        "failing",
        f"ourside:{incident.id}:failing",
        FAILING_SUBJECT,
        lines,
        "ourside_incident",
        str(incident.id),
        {
            "kind": incident.kind,
            "hop": incident.hop,
            "code": incident.code,
            "workspaces": incident.workspaces,
        },
    )


def _working(incident: Any, credentials: str, environment: str) -> Stage:
    lines = (
        f"Our own AWS access is working again: a check of our credentials worked at "
        f"{_utc(incident.ended_at)}.",
        f"It had failed since {_utc(incident.started_at)}: "
        + _what_failed(incident.kind, incident.hop, incident.code)
        + ".",
        f"Workspaces with a connection check that failed meanwhile: {incident.workspaces}",
        credentials,
        f"Environment: {environment}",
        "Nothing to clean up: their connections were left as they were, the next 6-hourly run "
        "checks them again, and bills, scans and prices catch up on their next runs "
        "(docs/11g RB-34 step 5).",
    )
    return Stage(
        "working",
        f"ourside:{incident.id}:working",
        WORKING_SUBJECT,
        lines,
        "ourside_incident",
        str(incident.id),
        {
            "kind": incident.kind,
            "hop": incident.hop,
            "code": incident.code,
            "workspaces": incident.workspaces,
        },
    )


def _expiring(certificate: Certificate, days: int, now: datetime, environment: str) -> Stage:
    left = certificate.expires - now
    hours = int(left.total_seconds() // 3600)
    lines = (
        f"The IAM Roles Anywhere certificate our broker uses expires at "
        f"{_utc(certificate.expires)} (in {hours} hours).",
        "Once it expires, every AWS call fails until a new one is in place.",
        "Rotate it now: docs/11g RB-20 step 7 (Staging setup with "
        "broker_credentials=roles-anywhere; Production setup in production). See docs/11g RB-34.",
        f"Certificate: SHA-256 fingerprint starting {certificate.fingerprint}",
        f"Environment: {environment}",
    )
    return Stage(
        f"certificate_{days}d",
        f"ourside:certificate:{certificate.fingerprint}:{days}",
        CERTIFICATE_SUBJECTS[days],
        lines,
        "certificate",
        certificate.fingerprint,
        {"expires": _utc(certificate.expires)},
    )


def _warning_due(certificate: Certificate, now: datetime) -> int | None:
    """The certificate warning due at ``now``: 1 (within a day), 7 (within 7 days), or None
    (further off, or already expired)."""
    left = certificate.expires - now
    if left <= timedelta(0):
        return None
    for days in sorted(WARN_DAYS):
        if left <= timedelta(days=days):
            return days
    return None


@dataclass(frozen=True)
class Swept:
    status: Literal["off", "quiet", "sent", "no_recipient"]
    #: "failing" while an incident is open; "working" when our credentials just worked.
    access: Literal["failing", "working", "unknown"] = "unknown"
    probe: Probe | None = None
    credentials: Literal["iam-user", "roles-anywhere"] | None = None
    #: Emails the mailer took this run.
    sent: int = 0


async def _workspaces(session: Any, since: datetime) -> int:
    found = await session.execute(WORKSPACES, {"tasks": CHECK_TASKS, "since": since})
    return int(found.scalar_one())


async def _decide(session: Any, now: datetime, probe: Probe) -> None:
    """End the open incident when our credentials worked; else count its workspaces again; or
    open one when the threshold is met."""
    open_row = (await session.execute(OPEN)).one_or_none()
    if open_row is not None:
        if probe == "ok":
            await session.execute(END, {"now": now, "id": open_row.id})
        else:
            n = await _workspaces(session, open_row.started_at)
            await session.execute(TOUCHED, {"n": n, "id": open_row.id})
        return
    window = (await session.execute(SINCE_OK, {"now": now})).one()
    if window.first is None or window.newest - window.first < PERSIST:
        return
    if now - window.newest > FRESH:
        return
    newest = (await session.execute(NEWEST, {"now": now})).one()
    await session.execute(
        OPEN_INCIDENT,
        {
            "id": uuid7(),
            "started": window.first,
            "now": now,
            "kind": newest.kind,
            "hop": newest.hop,
            "code": newest.code,
            "n": await _workspaces(session, window.first),
        },
    )


async def _claim(key: str, to: str, subject: str) -> uuid.UUID | None:
    async with get_sessionmaker()() as session, session.begin():
        found = await session.execute(
            CLAIM, {"id": uuid7(), "k": key, "to": to, "subject": subject}
        )
        row = found.one_or_none()
    return None if row is None else row.id


async def _record(line: uuid.UUID, outcome: Any, error: str | None) -> None:
    note_after = NOTE_AFTER.get(outcome)
    words = f"{note_after}: {error}" if note_after else error
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            RECORD,
            {
                "id": line,
                "status": STATUS_AFTER[outcome],
                "error": None if words is None else words[:500],
            },
        )


async def _send(stage: Stage, to: list[str], deadline: float) -> tuple[int, int]:
    """Each staff address its own email, at most once (claimed, sent with no connection held,
    recorded): (tried, sent)."""
    tried = sent = 0
    for done, address in enumerate(to):
        if time.monotonic() >= deadline:
            log.warning(
                "our own AWS access alert (%s): out of time after %d of %d addresses",
                stage.name,
                done,
                len(to),
            )
            break
        line = await _claim(stage.key, address, stage.subject)
        if line is None:
            continue  # sent, being sent (its outcome unknown) or skipped
        tried += 1
        # Logged as "broker access alert email <key> not sent: <type>" (RB-29).
        outcome, error = await attempt(
            stage.email(address), what="broker access alert", ref=stage.key
        )
        await _record(line, outcome, error)
        sent += outcome == "sent"
    return tried, sent


async def run(now: datetime) -> Swept:
    """One sweep at ``now``. Off (``ourside_alerts``): nothing read, called, sent or written."""
    settings = get_settings()
    if not settings.ourside_alerts:
        return Swept("off")
    deadline = time.monotonic() + SEND_BUDGET_S
    roles_anywhere = settings.uses_roles_anywhere
    credentials: Literal["iam-user", "roles-anywhere"] = (
        "roles-anywhere" if roles_anywhere else "iam-user"
    )
    certificate = _certificate(settings)
    probed, refusal = await probe()

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        if probed != "no_answer":
            await session.execute(SIGNAL, _signal(now, refusal))
        await session.execute(PRUNE, {"before": now - KEEP})
        await _decide(session, now, probed)
        latest = (await session.execute(LATEST)).one_or_none()
        codes = (
            (await session.execute(CODES, {"since": latest.started_at, "until": now})).all()
            if latest is not None and latest.ended_at is None
            else []
        )

    line = _credentials_line(certificate, roles_anywhere)
    stages: list[Stage] = []
    failing = latest is not None and latest.ended_at is None
    if latest is not None and failing:
        stages.append(_failing(latest, codes, line, settings.environment))
    elif latest is not None and now - latest.ended_at <= WORKING_FOR:
        stages.append(_working(latest, line, settings.environment))
    if certificate is not None:
        days = _warning_due(certificate, now)
        if days is not None:
            stages.append(_expiring(certificate, days, now, settings.environment))

    access: Literal["failing", "working", "unknown"] = (
        "failing" if failing else "working" if probed == "ok" else "unknown"
    )
    to = sorted(settings.ourside_alert_recipients)
    sent, unaddressed = 0, False
    for stage in stages:
        if not to:
            log.warning("our own AWS access alert (%s): no staff address to email", stage.name)
            unaddressed = True
            continue
        tried, delivered = await _send(stage, to, deadline)
        sent += delivered
        if not tried:
            continue
        if delivered < tried:
            log.warning(
                "our own AWS access alert (%s): %d of %d emails sent",
                stage.name,
                delivered,
                tried,
            )
        # After the sends, in its own short transaction (the audit chain takes a lock).
        async with maker() as session, session.begin():
            await audit.record(
                session,
                tenant_id=None,
                actor=Actor(type="system"),
                action="ourside.alert",
                target_type=stage.target_type,
                target_id=stage.target_id,
                after={
                    "stage": stage.name,
                    **stage.audited,
                    "recipients": len(to),
                    "tried": tried,
                    "sent": delivered,
                },
            )
    status: Literal["quiet", "sent", "no_recipient"] = (
        "sent" if sent else "no_recipient" if unaddressed else "quiet"
    )
    return Swept(status, access, probed, credentials, sent)


# Every 15 minutes. Procrastinate defers each scheduled time once, whatever the number of
# workers, and the locks keep one sweep at a time (a sweep still running holds the next one
# back). It is not retried: the next sweep, 15 minutes later, is the retry, and an email whose
# send Postmark certainly refused is tried again then.
@blueprint.periodic(cron="*/15 * * * *")
@blueprint.task(
    name="ourside.sweep",
    queue="notifications",
    queueing_lock="ourside.sweep",
    lock="ourside.sweep",
)
async def sweep(timestamp: int) -> str:
    return (await run(datetime.now(UTC))).status
