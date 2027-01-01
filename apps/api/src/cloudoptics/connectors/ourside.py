"""Staff are emailed when our own AWS access fails (OURSIDE-ALERT; docs/11g RB-34, ADR-029 §8).

Every AWS call starts from the broker's own credentials (ADR-007): an access key (``iam-user``)
or an IAM Roles Anywhere session. When they fail, or AWS stops answering our worker, every
connection's checks fail at once, and since 3a-HOLD-3 that decides nothing about any customer.
This module is how staff hear of it.

``ourside.sweep`` runs every 15 minutes. It asks AWS who we are (STS GetCallerIdentity on the
broker's session) and records the outcome (``ourside_signal``, ``source`` "sweep"): ``ok``,
``refused`` or ``no_answer``. GetCallerIdentity needs no permission ("No permissions are required
to perform this operation"; an explicit deny does not stop it), so whatever fails it is ours
(``probed``): our credentials or our configuration (no credentials at all, a key that cannot be
read, a wrong secret), or the network and AWS not answering. It touches no customer.

No answer (``unanswered``): botocore's transport errors (unreachable, timed out, the connection
closed), the session factory's ``RenewalInProgress`` (another caller's renewal had not ended), AWS
"not now" (``aws.not_now``: throttled, a server error), at the broker role's renewal too, and IAM
Roles Anywhere's own (``RolesAnywhereError.not_now``: 429, 5xx, the network). A caller that waited
on another's renewal gets what that renewal got: a refusal is a refusal for both (review S5).

The connection checks record what they learnt about our access (``note``, ``source`` "check",
with the check's job id): a refusal about our own credentials at the AssumeRole
(``CouldNotCheck.ours``: a code of ``aws.OUR_CREDENTIALS``, a refused renewal of the broker
role), any refused ``RolesAnywhereError``, and no answer at the AssumeRole (``classify``).
Never a customer's answer: their role refusing us (AccessDenied, #236), or a later check made
as their role in their account. A renewal of our credentials refused while the current ones
still work (``SessionFactory.renewal_failures``, logged "broker credentials not renewed") is
recorded too (``source`` "renewal"), minutes before the outage; a sweep whose transaction fails
gives them back, so the next one records them (review N8). One clock: the sweep takes the
database's time (``now()``, as the checks' rows do), and a renewal's row is placed by its age
(review N9). No row holds a workspace, connection, account, ARN or AWS's message.

An incident opens (at most one open: a partial unique index) in one of two ways:

- **Refused** (``PERSIST``): the sweep's own call refused, and refusals (the sweep's, the checks'
  or the renewals') going back at least 10 minutes, with no sweep between whose own call was not
  refused. With a sweep every 15 minutes that is two sweeps in a row refused, or one refused
  sweep after 10 minutes of refused checks. A sweep that worked, or got no answer, starts this
  count again, so two one-off refusals around a sweep with no answer are not an outage by
  themselves (review N1); the next count takes them. One refusal is not enough: a key
  rotation (RB-09), IAM's eventual consistency and a clock skew (RequestExpired) each fail
  calls for a few minutes and then heal themselves, and an email about something that has
  healed asks staff to do nothing (Google SRE book, "Monitoring Distributed Systems": "Every
  page should be actionable"). The number of workspaces does not enter it: no customer can
  cause these codes, so a second workspace adds no evidence.
  The cost: a failure that heals within about 10 to 25 minutes may send its two emails, and one
  that heals in under about 10 is never emailed (the log still has it).
- **Failing** (``FAILED_SWEEPS``): four sweeps in a row whose own call failed, refused or no
  answer in any mix, restarted only by a sweep whose call worked (review S5: refusals and no
  answers taking turns never met either count alone). The kind is the last sweep's: no answer,
  or the refusal's. Customers' data stops as surely when AWS does not answer us as when it
  refuses us, but short gaps (a network blip, an AWS event of a few minutes) heal by themselves.
  Four sweeps are 45 minutes from the first, and the first comes 0 to 15 minutes into the
  outage, so it is emailed at the 4th failing sweep: normally 45 to 60 minutes from its start,
  from about 30 when a sweep runs late or a stalled one is queued again just before the next,
  and 75 with one sweep missed. That is inside the 90 minutes a customer's data may be late
  before someone must know (review B2, N11); shorter gaps pass with a log line each sweep.

It ends only when the sweep's own call works; another failure, or no answer, ends nothing. Its
emails go once to each staff address (``platform_admin_emails``), through the email-once rules
(``notifications.once``: claimed, then sent, then recorded; an unclear outcome is never sent
again, a certain refusal is tried again by the next run):

- ``failing``, while it is open: what failed, since when, the calls by code, how many
  workspaces had a check stopped on our side since then (a count, from the checks' jobs in the
  queue), the credentials in use, and "see docs/11g RB-34";
- ``working``, once it ended, for a day: when it worked again and how many workspaces were
  touched. Every incident ended within the day is due, so a new incident never drops the last
  one's (review S3). A new failure after that is a new incident, with its own emails.

With Roles Anywhere the certificate's expiry is watched too: one email at 7 days before it and
one at 1 day (the 1-day one only, when first seen within a day). An expired certificate sends
no third warning: CreateSession fails, which is the failing email.

With no staff address the sweep logs it and records it on the incident (``no_recipient``).
Each sweep's end is recorded (``ourside_sweep``), so RB-34's A4 can tell that it stopped.

Off (``ourside_alerts``; unset, on in staging and production only): nothing is read, called,
sent or written, by the job or the checks.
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
from botocore.exceptions import ClientError, HTTPClientError
from botocore.exceptions import ConnectionError as Unreachable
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
    RenewalFailure,
    RenewalInProgress,
    not_now,
)
from cloudoptics.connectors.rolesanywhere import RolesAnywhereError, load_certificates
from cloudoptics.connectors.validation import CouldNotCheck
from cloudoptics.notifications.email import Email, attempt
from cloudoptics.notifications.once import NOTE_AFTER, STATUS_AFTER
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.jobs import running_job
from cloudoptics.platform.logs import error_summary
from cloudoptics.platform.settings import Settings, get_settings

log = logging.getLogger(__name__)

blueprint = procrastinate.Blueprint()

#: A refusal's kind; an incident's is one of these or ``no_answer``.
Kind = Literal["broker_credentials", "roles_anywhere"]
Outcome = Literal["refused", "no_answer"]
Probe = Literal["ok", "refused", "no_answer"]
Source = Literal["sweep", "check", "renewal"]

#: Refusals must span this long, with no other sweep between, before staff are emailed.
PERSIST = timedelta(minutes=10)
#: Sweeps in a row whose own call failed (refused or no answer, in any mix) before staff are
#: emailed: 45 minutes from the first.
FAILED_SWEEPS = 4
#: The "working again" email is due for this long after the incident ended (a send Postmark
#: certainly refused is tried again by each run meanwhile).
WORKING_FOR = timedelta(days=1)
#: Signals and sweeps older than this are deleted by the job.
KEEP = timedelta(days=30)
#: Staff email lines (a staff address each) older than this are deleted by the job (review N3).
LINES_KEEP = timedelta(days=90)
#: The certificate warnings: days before it expires.
WARN_DAYS = (7, 1)
#: The sends stop after this many seconds, inside the job's time limit
#: (``platform.jobs.TASK_TIMEOUTS``, 5 minutes), so its audit row is always written.
SEND_BUDGET_S = 4 * 60

TAG = "ourside-alert"
FAILING_SUBJECT = "Our own AWS access is failing (RB-34)"
NO_ANSWER_SUBJECT = "AWS is not answering our own calls (RB-34)"
WORKING_SUBJECT = "Our own AWS access is working again (RB-34)"
CERTIFICATE_SUBJECTS = {
    7: "Roles Anywhere certificate expires within 7 days (RB-34)",
    1: "Roles Anywhere certificate expires within 1 day (RB-34)",
}
#: The hops: the sweep's own call, Roles Anywhere's CreateSession, the broker role's renewal,
#: waiting for another caller's renewal, and the customer's AssumeRole that we sign.
IDENTITY_HOP = "get_caller_identity"
SESSION_HOP = "create_session"
BROKER_HOP = "broker_role"
WAIT_HOP = "broker_session"
ASSUME_HOP = "assume_role"

# Literal statements only; values are always bound parameters.
SIGNAL = text(
    "INSERT INTO ourside_signal (id, at, source, outcome, kind, hop, code, job_id) "
    "VALUES (:id, COALESCE(CAST(:at AS timestamptz), now()), :source, :outcome, :kind, :hop, "
    ":code, :job)"
)
PRUNE = text("DELETE FROM ourside_signal WHERE at < :before")
PRUNE_SWEEPS = text("DELETE FROM ourside_sweep WHERE finished_at < :before")
PRUNE_LINES = text("DELETE FROM staff_notification WHERE created_at < :before")
OPEN = text("SELECT id, started_at FROM ourside_incident WHERE ended_at IS NULL FOR UPDATE")
END = text("UPDATE ourside_incident SET ended_at = GREATEST(:now, opened_at) WHERE id = :id")
TOUCHED = text("UPDATE ourside_incident SET workspaces = :n WHERE id = :id")
#: The first refusal since the last sweep whose own call was not refused (all of them, if none).
RUN = text(
    "SELECT min(at) FROM ourside_signal WHERE outcome = 'refused' AND at <= :now AND at > "
    "COALESCE((SELECT max(at) FROM ourside_signal WHERE source = 'sweep' "
    "AND outcome <> 'refused' AND at <= :now), '-infinity')"
)
#: The sweeps in a row whose own call failed (refused or no answer) since the last one whose
#: call worked, and the first of them (review S5).
STREAK = text(
    "SELECT count(*) AS n, min(at) AS first FROM ourside_signal "
    "WHERE source = 'sweep' AND outcome <> 'ok' AND at <= :now AND at > "
    "COALESCE((SELECT max(at) FROM ourside_signal WHERE source = 'sweep' "
    "AND outcome = 'ok' AND at <= :now), '-infinity')"
)
OPEN_INCIDENT = text(
    "INSERT INTO ourside_incident (id, started_at, opened_at, kind, hop, code, workspaces) "
    "VALUES (:id, :started, GREATEST(:now, :started), :kind, :hop, :code, :n) "
    "ON CONFLICT ((true)) WHERE ended_at IS NULL DO NOTHING"
)
#: The incidents with an email due: the open one, and every one that ended since ``:since``.
DUE = text(
    "SELECT id, started_at, opened_at, ended_at, kind, hop, code, workspaces "
    "FROM ourside_incident WHERE ended_at IS NULL OR ended_at >= :since ORDER BY opened_at"
)
#: The calls that failed (refused or no answer) since the incident started, by code and call.
CODES = text(
    "SELECT code, hop, count(*) AS n FROM ourside_signal "
    "WHERE outcome <> 'ok' AND at >= :since AND at <= :until "
    "GROUP BY code, hop ORDER BY n DESC, code, hop LIMIT 10"
)
#: Workspaces whose queued check was stopped on our side since ``since``: a count only, read
#: from those checks' jobs in the queue (as RB-34's A2 reads the queue), so nothing of theirs is
#: kept here, and a check that failed for the customer's own reason is not counted (review N5).
WORKSPACES = text(
    "SELECT count(DISTINCT j.args ->> 'tenant_id') FROM ourside_signal s "
    "JOIN procrastinate_jobs j ON j.id = s.job_id "
    "WHERE s.source = 'check' AND s.at >= :since"
)
UNADDRESSED = text(
    "UPDATE ourside_incident SET no_recipient = true WHERE id = ANY(CAST(:ids AS uuid[]))"
)
SWEPT = text(
    "INSERT INTO ourside_sweep (id, probe, status, sent) VALUES (:id, :probe, :status, :sent)"
)
#: The database's time: the sweep's rows keep the clock the checks' rows keep (review N9).
DB_NOW = text("SELECT now()")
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
class Fault:
    """Our own AWS access failing at one call: ``refused`` (with its ``kind``) or ``no_answer``
    (no kind), the call (``hop``) and AWS's code, Roles Anywhere's ``RolesAnywhereError.code``
    or the error's type. Nothing else."""

    outcome: Outcome
    kind: Kind | None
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


def _named(exc: BaseException) -> str:
    """What a failure is logged as: AWS's code or Roles Anywhere's, else the type."""
    if isinstance(exc, ClientError):
        return _aws_code(exc)
    if isinstance(exc, RolesAnywhereError):
        return exc.code
    return type(exc).__name__


def unanswered(exc: BaseException) -> bool:
    """AWS gave no answer about our access: botocore's transport errors (its
    ``ConnectionError``: unreachable, the connection timed out; ``HTTPClientError``: the read
    timed out, the connection closed), the session factory's ``RenewalInProgress`` (another
    caller's renewal had not ended), AWS "not now" (``aws.not_now``: throttled, a server error;
    at the broker role's renewal too, review S1), or IAM Roles Anywhere's
    (``RolesAnywhereError``). Not any other ``TimeoutError``: another cloud's check raises those
    too, and they say nothing about our AWS access (review N12)."""
    if isinstance(exc, (Unreachable, HTTPClientError, RenewalInProgress)):
        return True
    if isinstance(exc, ClientError):
        return not_now(exc)
    return isinstance(exc, RolesAnywhereError) and exc.not_now


def _where(exc: BaseException, hop: str) -> str:
    if isinstance(exc, RolesAnywhereError):
        return SESSION_HOP
    if isinstance(exc, BrokerRenewalError):
        return BROKER_HOP
    if isinstance(exc, RenewalInProgress):
        return WAIT_HOP
    return hop


def classify(exc: BaseException, hop: str | None = None) -> Fault | None:
    """What a connection check's failure says about our own access (``note``): refused, no
    answer to our own call, or None (the customer's answer, a later check's, anything else).
    ``hop``: the call that raised it, when the caller knows (else the operation's name)."""
    if isinstance(exc, CouldNotCheck):
        code = _clean_code(exc.code)
        if exc.ours:
            return Fault("refused", "broker_credentials", exc.ours, code)
        # No answer at the AssumeRole is no answer to our own STS call; a later check is made as
        # the customer's role in their account, and says nothing about ours.
        return Fault("no_answer", None, ASSUME_HOP, code) if exc.check == ASSUME_HOP else None
    called = hop or (_hop(exc.operation_name) if isinstance(exc, ClientError) else "aws_call")
    if unanswered(exc):
        return Fault("no_answer", None, _where(exc, called), _clean_code(_named(exc)))
    if isinstance(exc, RolesAnywhereError):
        return Fault("refused", "roles_anywhere", SESSION_HOP, _clean_code(exc.code))
    if isinstance(exc, BrokerRenewalError):
        return Fault("refused", "broker_credentials", BROKER_HOP, _clean_code(_aws_code(exc)))
    if isinstance(exc, ClientError) and _aws_code(exc) in OUR_CREDENTIALS:
        return Fault("refused", "broker_credentials", called, _clean_code(_aws_code(exc)))
    return None


def _ours(exc: BaseException, hop: str) -> Fault:
    """A failure of a call only our own credentials and configuration decide: no answer, or
    ours (``classify``, or else refused with the error's code or type)."""
    fault = classify(exc, hop)
    if fault is not None:
        return fault
    return Fault("refused", "broker_credentials", hop, _clean_code(_named(exc)))


def probed(exc: BaseException) -> Fault:
    """The sweep's own call failed. GetCallerIdentity needs no permission, so everything but
    no answer is ours: NoCredentialsError (no key at all), the ValueError of a key that cannot
    be read, SignatureDoesNotMatch (a wrong secret) and the rest (review B1). Only our AWS call
    runs there, so any timeout is no answer."""
    if isinstance(exc, TimeoutError) and not isinstance(exc, RenewalInProgress):
        return Fault("no_answer", None, IDENTITY_HOP, _clean_code(type(exc).__name__))
    return _ours(exc, IDENTITY_HOP)


def _signal(
    at: datetime | None, source: Source, fault: Fault | None, job: int | None = None
) -> dict[str, Any]:
    return {
        "id": uuid7(),
        "at": at,
        "source": source,
        "outcome": "ok" if fault is None else fault.outcome,
        "kind": None if fault is None else fault.kind,
        "hop": IDENTITY_HOP if fault is None else fault.hop,
        "code": None if fault is None else fault.code,
        "job": job,
    }


async def note(exc: BaseException) -> None:
    """Record what a connection check's failure says about our own access (``classify``),
    with the check's job (``platform.jobs.running_job``), in a transaction of its own. Best
    effort: never raises, so the check fails as it would have (the queue retries it); the log
    names the error's type only. Off (``ourside_alerts``), nothing."""
    try:
        if not get_settings().ourside_alerts:
            return
        fault = classify(exc)
        if fault is None:
            return
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(SIGNAL, _signal(None, "check", fault, running_job.get()))
    except Exception as err:
        log.warning("our own AWS access: a refusal was not recorded: %s", error_summary(err))


def _ask_aws() -> None:
    from cloudoptics.connectors.service import get_session_factory

    sts = get_session_factory().broker_client("sts", STACK_REGION, CHECK_CONFIG)
    sts.get_caller_identity()


async def probe() -> tuple[Probe, Fault | None]:
    """The sweep's own check of our credentials: STS GetCallerIdentity on the broker's session
    (bounded by ``CHECK_CONFIG``), in a thread."""
    try:
        await run_in_threadpool(_ask_aws)
    except Exception as exc:
        fault = probed(exc)
        if fault.outcome == "no_answer":
            log.warning(
                "our own AWS access: the check of our credentials got no answer: %s", fault.code
            )
            return "no_answer", fault
        log.warning("our own AWS access refused: %s at %s (%s)", fault.code, fault.hop, fault.kind)
        return "refused", fault
    return "ok", None


@dataclass(frozen=True)
class Renewals:
    """What ``_renewals`` took from the session factory: the refusals, each with how long ago it
    happened, and everything taken, to give back if the sweep cannot record them (review N8)."""

    refused: list[tuple[timedelta, Fault]]
    taken: list[RenewalFailure]


def _renewals() -> Renewals:
    """The renewals of our credentials refused while the current ones still worked, since the
    last sweep (``SessionFactory.renewal_failures``), each with its age, so its row keeps the
    time it happened (review N7, N9). One that got no answer is left to the sweep's own call."""
    from cloudoptics.connectors.service import get_session_factory

    try:
        failures = get_session_factory().renewal_failures()
    except Exception:
        return Renewals([], [])  # no session factory: the sweep's own call has just said why
    refused = []
    for failure, age in failures:
        hop = BROKER_HOP if failure.renewing == "broker_role" else SESSION_HOP
        fault = _ours(failure.error, hop)
        if fault.outcome == "refused":
            refused.append((age, fault))
    return Renewals(refused, [failure for failure, _ in failures])


def _give_back(taken: list[RenewalFailure]) -> None:
    """The sweep's transaction failed: the next sweep records these (review N8)."""
    if not taken:
        return
    from cloudoptics.connectors.service import get_session_factory

    try:
        get_session_factory().give_back_renewal_failures(taken)
    except Exception as exc:
        log.warning("our own AWS access: renewal failures not given back: %s", error_summary(exc))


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
        log.warning("our own AWS access: the certificate could not be read: %s", error_summary(exc))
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
    what = {
        "roles_anywhere": "IAM Roles Anywhere gave us no session",
        "no_answer": "AWS gave no answer to our own calls",
    }.get(kind, "our broker credentials failed")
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


def _audited(incident: Any) -> dict[str, Any]:
    return {
        "kind": incident.kind,
        "hop": incident.hop,
        "code": incident.code,
        "workspaces": incident.workspaces,
    }


def _failing(incident: Any, codes: Sequence[Any], credentials: str, environment: str) -> Stage:
    no_answer = incident.kind == "no_answer"
    what = _what_failed(incident.kind, incident.hop, incident.code)
    lines = (
        ("AWS is not answering our own calls: " if no_answer else "Our own AWS access is failing: ")
        + what
        + ".",
        f"Since: {_utc(incident.started_at)}",
        "Calls that failed since then (refused or no answer), by code and call:",
        *(f"- {c.code} at {c.hop}: {c.n}" for c in codes),
        f"Workspaces whose connection check failed on our side since then: {incident.workspaces}",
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
        NO_ANSWER_SUBJECT if no_answer else FAILING_SUBJECT,
        lines,
        "ourside_incident",
        str(incident.id),
        _audited(incident),
    )


def _working(incident: Any, credentials: str, environment: str) -> Stage:
    lines = (
        f"Our own AWS access is working again: a check of our credentials worked at "
        f"{_utc(incident.ended_at)}.",
        f"It had failed since {_utc(incident.started_at)}: "
        + _what_failed(incident.kind, incident.hop, incident.code)
        + ".",
        f"Workspaces whose connection check failed on our side meanwhile: {incident.workspaces}",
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
        _audited(incident),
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
    found = await session.execute(WORKSPACES, {"since": since})
    return int(found.scalar_one())


async def _decide(session: Any, now: datetime, probe: Probe, fault: Fault | None) -> None:
    """End the open incident when the sweep's own call worked, else count its workspaces again;
    or open one when either threshold is met: refusals for ``PERSIST`` (the sooner, for a
    refusal), or ``FAILED_SWEEPS`` failing sweeps in a row."""
    open_row = (await session.execute(OPEN)).one_or_none()
    if open_row is not None:
        if probe == "ok":
            await session.execute(END, {"now": now, "id": open_row.id})
        else:
            n = await _workspaces(session, open_row.started_at)
            await session.execute(TOUCHED, {"n": n, "id": open_row.id})
        return
    if fault is None:
        return
    first = None
    if probe == "refused":
        first = (await session.execute(RUN, {"now": now})).scalar_one()
        if first is not None and now - first < PERSIST:
            first = None
    if first is None:
        streak = (await session.execute(STREAK, {"now": now})).one()
        if streak.n < FAILED_SWEEPS:
            return
        first = streak.first
    kind = "no_answer" if probe == "no_answer" else fault.kind or "broker_credentials"
    await session.execute(
        OPEN_INCIDENT,
        {
            "id": uuid7(),
            "started": first,
            "now": now,
            "kind": kind,
            "hop": fault.hop,
            "code": fault.code,
            "n": await _workspaces(session, first),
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


async def run(now: datetime | None = None) -> Swept:
    """One sweep, at the database's time (``now()``) unless ``now`` is given (tests). Off
    (``ourside_alerts``): nothing read, called, sent or written."""
    settings = get_settings()
    if not settings.ourside_alerts:
        return Swept("off")
    deadline = time.monotonic() + SEND_BUDGET_S
    roles_anywhere = settings.uses_roles_anywhere
    credentials: Literal["iam-user", "roles-anywhere"] = (
        "roles-anywhere" if roles_anywhere else "iam-user"
    )
    certificate = _certificate(settings)
    probed_now, fault = await probe()
    renewals = _renewals()

    maker = get_sessionmaker()
    try:
        async with maker() as session, session.begin():
            if now is None:
                now = (await session.execute(DB_NOW)).scalar_one()
            # Each age was measured when the renewals were taken, before this transaction: a
            # row can land up to the pool's wait later than the renewal happened, never after
            # this sweep's own row (review N14).
            for age, refused in renewals.refused:
                await session.execute(SIGNAL, _signal(now - age, "renewal", refused))
            await session.execute(SIGNAL, _signal(now, "sweep", fault))
            await session.execute(PRUNE, {"before": now - KEEP})
            await session.execute(PRUNE_SWEEPS, {"before": now - KEEP})
            await session.execute(PRUNE_LINES, {"before": now - LINES_KEEP})
            await _decide(session, now, probed_now, fault)
            due = (await session.execute(DUE, {"since": now - WORKING_FOR})).all()
            codes: dict[Any, Sequence[Any]] = {}
            for incident in due:
                if incident.ended_at is None:
                    found = await session.execute(
                        CODES, {"since": incident.started_at, "until": now}
                    )
                    codes[incident.id] = found.all()
    except BaseException:
        # A cancel after the commit reached the server records these twice (review N15: accepted).
        _give_back(renewals.taken)
        raise
    assert now is not None

    line = _credentials_line(certificate, roles_anywhere)
    #: Each email due, and the incident it is about (None: the certificate's).
    stages: list[tuple[Stage, Any]] = []
    for incident in due:
        if incident.ended_at is None:
            stages.append(
                (_failing(incident, codes[incident.id], line, settings.environment), incident.id)
            )
        else:
            stages.append((_working(incident, line, settings.environment), incident.id))
    if certificate is not None:
        days = _warning_due(certificate, now)
        if days is not None:
            stages.append((_expiring(certificate, days, now, settings.environment), None))

    failing = any(incident.ended_at is None for incident in due)
    access: Literal["failing", "working", "unknown"] = (
        "failing" if failing else "working" if probed_now == "ok" else "unknown"
    )
    to = sorted(settings.platform_admins)
    sent = 0
    unaddressed: list[Any] = []
    for stage, about in stages:
        if not to:
            log.warning("our own AWS access alert (%s): no staff address to email", stage.name)
            unaddressed.append(about)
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
    # Last: no staff address, on each incident it left unemailed (RB-34's A5), and this sweep's
    # end (A4: a sweep that never gets here is a sweep that did not run).
    async with maker() as session, session.begin():
        ids = [about for about in unaddressed if about is not None]
        if ids:
            await session.execute(UNADDRESSED, {"ids": ids})
        await session.execute(
            SWEPT, {"id": uuid7(), "probe": probed_now, "status": status, "sent": sent}
        )
    return Swept(status, access, probed_now, credentials, sent)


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
    return (await run()).status
