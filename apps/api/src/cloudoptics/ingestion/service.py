"""Ingest a connection's CUR 2.0 export into ``cost_daily`` (docs/11c §1.1 F1-F4).

Unit of work: (connection, billing period, export version). A version is loaded once; a new
AWS delivery for the same period (a restatement) replaces that period's aggregates in one
transaction, so readers see either the old or the new numbers (docs/11b §2.5). A version
that fails a blocking check is recorded as failed and the previous good one stays live.

What goes wrong on one version is that version's alone (CUR-CONTINUE): an error from the bill
or the bucket (``LOAD_ERRORS``, code ``load_failed``; a time limit reading S3 included), or from
our own code reading or storing it, or a database error that its own values caused
(``from_its_values``; code ``internal``), is recorded, the version is not stored, and the run
goes on with the next, so such a version never stops the newer months. The next poll tries it
again. Only the rest of the database's errors (its connection, a deadlock, a lock or statement
time limit, a shutdown...) or a cancellation (the job's deadline) stop the run
(``STOPS_A_LOAD``, ``stops_a_store``): it is recorded, and ``ingest_connection`` raises it. The
job (``jobs.ingest``) gets it in ``IngestResult.stopped`` instead, queues the follow-ups of the
months stored before it, and then raises it, so the job fails and its retry runs (the retry skips
those months, as they are loaded).

Sources (read 1 Jan 2027): AWS Data Exports, "Understanding export delivery"
(https://docs.aws.amazon.com/cur/latest/userguide/dataexports-export-delivery.html): CUR 2.0 is
refreshed "at least once a day", and "After the billing period ends, AWS may update the export
delivery for the previous billing period within the first two weeks after it ended"; the
``Manifest.json`` "is only delivered once all of the export data files have been delivered".
Python 3.13 asyncio: ``CancelledError`` "must be re-raised" in almost all situations, and
``asyncio.timeout()`` turns the cancellation into ``TimeoutError`` outside its block
(https://docs.python.org/3.13/library/asyncio-exceptions.html, asyncio-task.html).
Procrastinate's documentation, ``howto/advanced/retry``: "jobs will be retried on any type of
exceptions". PostgreSQL 16 documentation, Appendix A "PostgreSQL Error Codes" (read 1 and 2 Jan
2027): "the first two characters of an error code denote a class of errors"; class 22 is "Data
Exception", 23 "Integrity Constraint Violation" and 54 "Program Limit Exceeded" (54000
``program_limit_exceeded``, 54001 ``statement_too_complex``, 54011 ``too_many_columns``, 54023
``too_many_arguments``); 25006 ``read_only_sql_transaction`` is in class 25 "Invalid
Transaction State". psycopg 3 documentation, "errors": ``sqlstate`` is "The code
of the error, if received from the server" (``None`` for an error raised client-side); class 22
maps to ``DataError``, 23 to ``IntegrityError``, and 08, 40, 53 and 57 to ``OperationalError``.
Boto3 guide, "Retries" (https://docs.aws.amazon.com/boto3/latest/guide/retries.html, read 2 Jan
2027): the standard and adaptive modes retry the transient errors ``ConnectionError`` and
``HTTPClientError`` (botocore's ``ConnectTimeoutError`` and ``ReadTimeoutError`` are of these)
for a request; the page says nothing of reading a response's body. A time limit while
``S3ExportSource.download`` streams a data file's body is raised by botocore's
``StreamingBody.read`` itself (botocore 1.45.11), outside those retries: that version is
skipped as the bucket's (``load_failed``) and waits for the next poll (review #277 R1-N3).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import psycopg
import pyarrow as pa
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from cloudoptics.analytics import funnel
from cloudoptics.connectors.aws import STACK_REGION, session_name
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.connectors.service import get_connection, get_session_factory
from cloudoptics.ingestion.pipeline import LoadedExport, load_export
from cloudoptics.ingestion.source import (
    ExportSource,
    ExportTooLargeError,
    Manifest,
    ManifestError,
    S3ExportSource,
    manifest_keys,
    parse_manifest,
)
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.logs import error_summary
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

INGESTABLE = ("healthy", "degraded")
#: What a bill or the bucket can cause: the run goes on with the next version (``load_failed``).
LOAD_ERRORS = (ClientError, BotoCoreError, ManifestError, OSError, pa.ArrowException)
#: ``sync_run.error_code`` of a run in which our side failed (CUR-ROBUST): an error outside
#: ``LOAD_ERRORS`` on a version (which was skipped), or one that stopped the run.
INTERNAL = "internal"
#: The database (SQLAlchemy wraps the driver's errors; psycopg's own are listed too).
DATABASE_ERRORS: tuple[type[Exception], ...] = (SQLAlchemyError, psycopg.Error)
#: The SQLSTATE classes of a database error that the values sent cause (PostgreSQL Appendix A):
#: 22 "Data Exception" (a value the column's type refuses or cannot hold), 23 "Integrity
#: Constraint Violation" (a CHECK, NOT NULL, unique or foreign key) and 54 "Program Limit
#: Exceeded" (a value over one of the server's limits, such as a resource id too long for an
#: index entry; review #277 R1-N1). The other class-54 codes come from a statement's shape, which
#: is our SQL: every version would then be skipped, as with any error of our own code. Class 25
#: (a read-only database after a failover) and the rest are the database's: they stop the run.
VALUE_CLASSES = frozenset({"22", "23", "54"})
#: What stops the run while a version is read (in a worker thread, no database): the database.
#: A time limit reading S3 is the bucket's, as a manifest's is (``LOAD_ERRORS``: botocore's
#: timeouts are ``OSError`` and ``BotoCoreError``). The client retries a request's time limits,
#: not one while a data file's body streams (review #277 N3 and R1-N3).
#: A cancellation (the job's deadline reaches the run as one) is no ``Exception``: it always stops.
STOPS_A_LOAD: tuple[type[Exception], ...] = DATABASE_ERRORS
# How long recording a failed run may take, in seconds. After the deadline has cancelled the
# load nothing else bounds it (the app's connections have no statement_timeout), so a database
# that stops answering would hold the job, its worker slot and its bills:<connection> lock past
# the deadline (review #273 S1). TimeoutError is an Exception: the warning below reports it.
RECORD_S = 30

SourceFactory = Callable[[Any, uuid.UUID], ExportSource]

DELETE_SPLIT_DAILY = text(
    "DELETE FROM cost_split_daily WHERE connection_id = :c AND billing_period = :p"
)
INSERT_SPLIT_DAILY = text(
    "INSERT INTO cost_split_daily (tenant_id, connection_id, usage_date, billing_period, "
    "provider_account_id, region_id, kind, parent_resource_id, resource_id, service_code, "
    "usage_type, tag_set_hash, split_cost_usd, unused_cost_usd) VALUES (:t, :c, :d, :p, :acct, "
    ":region, :kind, :parent, :resource, :svc, :usage_type, :tags, :split, :unused)"
)


def _s3_source(conn: Any, tenant_id: uuid.UUID) -> ExportSource:
    external_id = get_encryptor().decrypt(bytes(conn.external_id_enc), tenant_id)
    session = get_session_factory().assume(
        conn.role_arn, external_id, session_name(tenant_id, "ingest")
    )
    return S3ExportSource(session.client("s3", conn.cur_region or STACK_REGION), conn.cur_bucket)


_source_factory: SourceFactory = _s3_source


def set_source_factory(factory: SourceFactory | None) -> None:
    """Swap where exports are read from (tests and local runs use a folder)."""
    global _source_factory
    _source_factory = factory or _s3_source


@dataclass
class IngestResult:
    status: Literal["skipped", "up_to_date", "succeeded", "partial", "failed"]
    loaded: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    records: int = 0
    loaded_periods: list[date] = field(default_factory=list)
    #: A version or manifest failed on our side and was skipped (``error_code`` ``internal``).
    internal: bool = False
    #: What stopped the run (the database, a cancellation), recorded already:
    #: ``ingest_connection`` raises it; the job raises it after queuing the follow-ups of
    #: ``loaded_periods`` (CUR-CONTINUE).
    stopped: BaseException | None = None


def discover(
    source: ExportSource, conn: Any
) -> tuple[list[Manifest], dict[date, tuple[str, Exception]]]:
    """The newest manifest of each billing period in the bucket and, per period, the manifest
    key that could not be read and why: a read or parse error, or one of our code's on a shape
    it does not expect (CUR-CONTINUE), which is that month's alone. Listing errors are raised.
    Runs in a worker thread: no database."""
    prefix = (conn.cur_prefix or "").strip("/")
    keys = manifest_keys(source.list_keys(f"{prefix}/" if prefix else ""))
    manifests: list[Manifest] = []
    unreadable: dict[date, tuple[str, Exception]] = {}
    for period, key in sorted(keys.items()):
        try:
            manifests.append(
                parse_manifest(
                    key,
                    source.read_text(key),
                    bucket=getattr(source, "bucket", None),
                    prefix=prefix,
                )
            )
        except Exception as exc:
            unreadable[period] = (key, exc)
    return manifests, unreadable


def _error_code(exc: Exception) -> str:
    if isinstance(exc, ExportTooLargeError):
        return f"too_large: {exc}"
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", "ClientError"))
    return type(exc).__name__


#: The S3 answers that mean an object is not there (Amazon S3 API Reference, ``Error``, read
#: 30 Dec 2026: NoSuchKey, "The specified key does not exist.", 404). Any other answer, such as
#: SlowDown (503, "Reduce your request rate.") or InternalError (500, "Please try again."), is a
#: failure of that read, not a sign the object is gone.
ABSENT = frozenset({"NoSuchKey"})


def is_absent(exc: Exception) -> bool:
    """The object read is not there (a folder source: the file does not exist)."""
    if isinstance(exc, ClientError):
        return _error_code(exc) in ABSENT
    return isinstance(exc, FileNotFoundError)


def from_its_values(exc: BaseException) -> bool:
    """A database error that the values of the version being stored caused (review #277 S1):
    the server's SQLSTATE class 22, 23 or 54 (``VALUE_CLASSES``), or the driver refusing a value
    before it is sent (psycopg: no ``sqlstate``; a ``DataError``, such as a NUL in a text, or a
    ``ProgrammingError``, such as a type it cannot adapt). The same values fail the same way
    at every poll, so it is that version's error, as our own code's would be."""
    error = exc.orig if isinstance(exc, DBAPIError) else exc
    if not isinstance(error, psycopg.Error):
        return False
    if error.sqlstate is None:
        return isinstance(error, psycopg.DataError | psycopg.ProgrammingError)
    return error.sqlstate[:2] in VALUE_CLASSES


def stops_a_store(exc: Exception) -> bool:
    """What stops the run while a version is stored: the database, except an error the
    version's own values caused (``from_its_values``), and the connection to it (``OSError``).
    The version's transaction is rolled back either way, so the next one starts clean."""
    if isinstance(exc, DATABASE_ERRORS):
        return not from_its_values(exc)
    return isinstance(exc, OSError)


async def ingest_connection(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> IngestResult:
    """Load every export version of one connection that is not loaded yet. Raises what stopped
    the run (the database, a cancellation), after recording it."""
    result = await run_ingest(tenant_id, connection_id)
    if result.stopped is not None:
        raise result.stopped
    return result


def _our_side(
    result: IngestResult, connection_id: uuid.UUID, period: date, where: str, exc: Exception
) -> None:
    """A version (``where``: month@version) or a manifest (its key) that our code could not
    read or store: recorded (``internal``) by ``error_summary``, never its message, and skipped
    with a warning (ids and the error's type only). It is not stored, so the next run tries it
    again; a fix in our code and a run load it."""
    summary = error_summary(exc)
    result.errors.append(f"{where}: {summary}")
    result.internal = True
    log.warning("cur.ingest: %s of %s was skipped (%s)", f"{period:%Y-%m}", connection_id, summary)


async def run_ingest(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> IngestResult:
    """``ingest_connection`` for the job (the AWS plug-in's ``BillingSource.ingest``): what
    stopped the run is returned in ``stopped``, not raised, so the job can queue the follow-ups
    of the months stored before it, then raise it (module docstring)."""
    maker = get_sessionmaker()
    started = datetime.now(UTC)
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        conn = await get_connection(session, connection_id)
        done = {
            (r.billing_period, r.export_version)
            for r in await session.execute(
                text(
                    "SELECT billing_period, export_version FROM ingest_batch "
                    "WHERE connection_id = :c"
                ),
                {"c": connection_id},
            )
        }
    if conn.status not in INGESTABLE or not conn.cur_bucket:
        return IngestResult("skipped")

    result = IngestResult("up_to_date")
    label = ""  # the version being loaded, for the run's detail
    try:
        try:
            source = await run_in_threadpool(_source_factory, conn, tenant_id)
            manifests, unreadable = await run_in_threadpool(discover, source, conn)
        except LOAD_ERRORS as exc:
            result.status = "failed"
            result.errors.append(_error_code(exc))
            await _record_run(maker, tenant_id, connection_id, started, result)
            return result
        for period, (key, unread) in sorted(unreadable.items()):
            if isinstance(unread, LOAD_ERRORS):  # S3's code or the type, never a message (N1)
                result.errors.append(f"{key}: {_error_code(unread)}")
            else:
                _our_side(result, connection_id, period, key, unread)

        settings = get_settings()
        norm_base = (
            Path(settings.normalised_dir) / f"tenant={tenant_id}"
            if settings.normalised_dir
            else None
        )
        for manifest in manifests:
            if (manifest.billing_period, manifest.export_version) in done:
                continue
            label = f"{manifest.billing_period:%Y-%m}@{manifest.export_version}"
            try:
                loaded = await run_in_threadpool(
                    load_export, source, manifest, norm_base, conn.provider
                )
            except STOPS_A_LOAD:
                raise
            except LOAD_ERRORS as exc:
                result.errors.append(f"{label}: {_error_code(exc)}")
                continue
            except Exception as exc:  # our own code on this version's bill
                _our_side(result, connection_id, manifest.billing_period, label, exc)
                continue
            try:
                async with maker() as session, session.begin():
                    await scope(session, tenant_id=tenant_id)
                    await _store(session, tenant_id, conn, loaded)
            except Exception as exc:
                if stops_a_store(exc):
                    raise
                # Our own code storing it, or a database error its own values caused: rolled
                # back with its transaction (the version is its own), and skipped.
                _our_side(result, connection_id, manifest.billing_period, label, exc)
                continue
            if loaded.ok:
                result.loaded.append(label)
                result.loaded_periods.append(manifest.billing_period)
                result.records += loaded.row_count
            else:
                result.rejected.append(label)
    except (Exception, asyncio.CancelledError) as exc:
        # The database or a cancellation (the job's deadline) stopped the run, or
        # our code failed outside any one version. Recorded before the job fails, so the
        # connection's runs never miss a failed load (CUR-ROBUST; shape 41): by the error's
        # type, SQLSTATE and constraint (error_summary), never its message, which can carry
        # bill data. The versions stored before it stay, and this one is not in ingest_batch,
        # so the next run tries it. Handed back in ``stopped``, not swallowed: the caller
        # raises it (the job after queuing the stored months' follow-ups).
        summary = error_summary(exc)
        result.errors.append(f"{label}: {summary}" if label else summary)
        result.status = "partial" if result.loaded else "failed"
        result.stopped = exc
        try:
            async with asyncio.timeout(RECORD_S):  # works in a cancelled task (3.11+)
                await _record_run(maker, tenant_id, connection_id, started, result, code=INTERNAL)
        except Exception as record_exc:  # the original error is the one the job reports
            log.warning(
                "cur.ingest: the failed run of %s was not recorded (%s)",
                connection_id,
                error_summary(record_exc),
            )
        return result

    if result.errors or result.rejected:
        result.status = "partial" if result.loaded else "failed"
    elif result.loaded:
        result.status = "succeeded"
    try:
        await _record_run(
            maker, tenant_id, connection_id, started, result,
            code=INTERNAL if result.internal else None,
        )  # fmt: skip
    except (Exception, asyncio.CancelledError) as exc:
        # The months are stored; the run stops here, and the job still queues their follow-ups.
        result.stopped = exc
    return result


async def _store(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conn: Any,
    loaded: LoadedExport,
    *,
    reload: bool = False,
) -> None:
    """Record the batch and, when it passed the checks, replace the period's aggregates.

    ``reload``: the version was loaded before; the batch gets a row of its own and the
    version's files point at it."""
    m = loaded.manifest
    batch_id = uuid7()
    period: date = m.billing_period
    await session.execute(
        text(
            "INSERT INTO ingest_batch (id, tenant_id, connection_id, billing_period, "
            "export_version, manifest_key, mapping_version, status, row_count, checks, "
            "error_code, reload) VALUES (:id, :t, :c, :p, :v, :key, :mv, :status, :rows, "
            "CAST(:checks AS jsonb), :code, :reload)"
        ),
        {
            "id": batch_id,
            "t": tenant_id,
            "c": conn.id,
            "p": period,
            "v": m.export_version,
            "key": m.key,
            "mv": loaded.mapping_version,
            "status": "succeeded" if loaded.ok else "failed",
            "rows": loaded.row_count,
            "checks": json.dumps([c.as_json() for c in loaded.checks]),
            "code": None if loaded.ok else "quality_check_failed",
            "reload": reload,
        },
    )
    if loaded.ok:
        scope_params = {"c": conn.id, "p": period, "id": batch_id}
        await session.execute(
            text(
                "UPDATE ingest_batch SET status = 'superseded' WHERE connection_id = :c "
                "AND billing_period = :p AND id <> :id AND status = 'succeeded'"
            ),
            scope_params,
        )
        await session.execute(
            text(
                "UPDATE billing_file SET status = 'superseded' WHERE connection_id = :c "
                "AND billing_period = :p AND batch_id <> :id"
            ),
            scope_params,
        )
        await session.execute(
            text("DELETE FROM cost_daily WHERE connection_id = :c AND billing_period = :p"),
            {"c": conn.id, "p": period},
        )
        if loaded.tag_sets:
            await session.execute(
                text(
                    "INSERT INTO tag_set (tenant_id, hash, tags) VALUES (:t, :h, "
                    "CAST(:tags AS jsonb)) ON CONFLICT DO NOTHING"
                ),
                [
                    {"t": tenant_id, "h": h, "tags": json.dumps(tags)}
                    for h, tags in loaded.tag_sets.items()
                ],
            )
        if loaded.rows:
            await funnel.emit(session, "first_costs", tenant_id=tenant_id, detail="bills")
            await session.execute(
                text(
                    "INSERT INTO cost_daily (tenant_id, connection_id, provider, usage_date, "
                    "billing_period, provider_account_id, service_code, service_name, "
                    "service_category, "
                    "region_id, usage_type, charge_category, tag_set_hash, billed_cost_usd, "
                    "effective_cost_usd, net_cost_usd, list_cost_usd, usage_quantity, "
                    "data_version) VALUES (:t, :c, :prov, :d, :p, :acct, :svc, :svc_name, :cat, "
                    ":region, :usage_type, :charge, :tags, :billed, :effective, :net, :list, "
                    ":qty, :v)"
                ),
                [
                    {
                        "t": tenant_id,
                        "c": conn.id,
                        "prov": conn.provider,
                        "d": r.usage_date,
                        "p": period,
                        "acct": r.account_id,
                        "svc": r.service_code,
                        "svc_name": r.service_name,
                        "cat": r.service_category,
                        "region": r.region_id,
                        "usage_type": r.usage_type,
                        "charge": r.charge_category,
                        "tags": r.tag_set_hash,
                        "billed": r.billed_cost,
                        "effective": r.effective_cost,
                        "net": r.net_cost,
                        "list": r.list_cost,
                        "qty": r.usage_quantity,
                        "v": m.export_version,
                    }
                    for r in loaded.rows
                ],
            )
        await session.execute(
            text(
                "DELETE FROM cost_resource_daily WHERE connection_id = :c AND billing_period = :p"
            ),
            {"c": conn.id, "p": period},
        )
        if loaded.resource_rows:
            await session.execute(
                text(
                    "INSERT INTO cost_resource_daily (tenant_id, connection_id, provider, "
                    "usage_date, billing_period, provider_account_id, service_code, region_id, "
                    "usage_type, resource_id, tag_set_hash, effective_cost_usd, usage_quantity, "
                    "list_cost_usd, sp_effective_usd, ri_effective_usd, "
                    "capacity_reservation_status, capacity_reservation_type) "
                    "VALUES (:t, :c, :prov, :d, :p, :acct, :svc, :region, :usage_type, :resource, "
                    ":tags, :effective, :qty, :list, :sp, :ri, :cr_status, :cr_type)"
                ),
                [
                    {
                        "t": tenant_id,
                        "c": conn.id,
                        "prov": conn.provider,
                        "d": r.usage_date,
                        "p": period,
                        "acct": r.account_id,
                        "svc": r.service_code,
                        "region": r.region_id,
                        "usage_type": r.usage_type,
                        "resource": r.resource_id,
                        "tags": r.tag_set_hash,
                        "effective": r.effective_cost,
                        "qty": r.usage_quantity,
                        "list": r.list_cost,
                        "sp": r.sp_effective,
                        "ri": r.ri_effective,
                        "cr_status": r.capacity_reservation_status,
                        "cr_type": r.capacity_reservation_type,
                    }
                    for r in loaded.resource_rows
                ],
            )
        # AWS split cost allocation lines (cost map stage 3): replaced with the period, in the
        # same transaction, never part of the totals above.
        await session.execute(DELETE_SPLIT_DAILY, {"c": conn.id, "p": period})
        if loaded.split_rows:
            await session.execute(
                INSERT_SPLIT_DAILY,
                [
                    {
                        "t": tenant_id,
                        "c": conn.id,
                        "d": r.usage_date,
                        "p": period,
                        "acct": r.account_id,
                        "region": r.region_id,
                        "kind": r.kind,
                        "parent": r.parent_resource_id,
                        "resource": r.resource_id,
                        "svc": r.service_code,
                        "usage_type": r.usage_type,
                        "tags": r.tag_set_hash,
                        "split": r.split_cost,
                        "unused": r.unused_cost,
                    }
                    for r in loaded.split_rows
                ],
            )
        if loaded.accounts:
            await session.execute(
                text(
                    "INSERT INTO cloud_account (id, tenant_id, connection_id, provider, "
                    "provider_account_id, name, account_type) VALUES (:id, :t, :c, :prov, :acct, "
                    ":name, :type) ON CONFLICT (tenant_id, provider, provider_account_id) "
                    "DO UPDATE SET name = COALESCE(EXCLUDED.name, cloud_account.name)"
                ),
                [
                    {
                        "id": uuid7(),
                        "t": tenant_id,
                        "c": conn.id,
                        "prov": conn.provider,
                        "acct": acct,
                        "name": name,
                        "type": conn.account_type if acct == conn.aws_account_id else "member",
                    }
                    for acct, name in sorted(loaded.accounts.items())
                ],
            )
    if loaded.files:
        await session.execute(
            text(
                "INSERT INTO billing_file (id, tenant_id, connection_id, batch_id, "
                "billing_period, export_version, object_key, sha256, size_bytes, row_count, "
                "status) VALUES (:id, :t, :c, :b, :p, :v, :key, :sha, :size, :rows, :status) "
                # A reload of a version takes its files over when it passes the checks.
                "ON CONFLICT (tenant_id, connection_id, billing_period, export_version, "
                "object_key) DO UPDATE SET batch_id = EXCLUDED.batch_id, "
                "sha256 = EXCLUDED.sha256, size_bytes = EXCLUDED.size_bytes, "
                "row_count = EXCLUDED.row_count, status = EXCLUDED.status "
                "WHERE EXCLUDED.status = 'aggregated'"
            ),
            [
                {
                    "id": uuid7(),
                    "t": tenant_id,
                    "c": conn.id,
                    "b": batch_id,
                    "p": period,
                    "v": m.export_version,
                    "key": f.key,
                    "sha": f.sha256,
                    "size": f.size_bytes,
                    "rows": f.row_count,
                    "status": "aggregated" if loaded.ok else "failed",
                }
                for f in loaded.files
            ],
        )


async def _record_run(
    maker: Any,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    started: datetime,
    result: IngestResult,
    *,
    code: str | None = None,
) -> None:
    """One ``sync_run`` row per ingest. ``code``: the error code when the caller knows it
    (``INTERNAL``); else it follows from the result."""
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await session.execute(
            text(
                "INSERT INTO sync_run (id, tenant_id, connection_id, job_type, scope, status, "
                "started_at, finished_at, records, error_code, error_detail) VALUES (:id, :t, "
                ":c, 'cur.ingest', CAST(:scope AS jsonb), :status, :started, now(), :records, "
                ":code, :detail)"
            ),
            {
                "id": uuid7(),
                "t": tenant_id,
                "c": connection_id,
                "scope": json.dumps({"loaded": result.loaded, "rejected": result.rejected}),
                "status": "succeeded" if result.status == "up_to_date" else result.status,
                "started": started,
                "records": result.records,
                "code": code
                or (
                    "quality_check_failed"
                    if result.rejected and not result.errors
                    else ("load_failed" if result.errors else None)
                ),
                "detail": "; ".join(result.errors)[:2000] or None,
            },
        )
