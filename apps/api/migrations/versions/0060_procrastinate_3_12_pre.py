# ruff: noqa: E501 - RESTORE_310 is upstream SQL, kept byte for byte.
"""Procrastinate 3.11 and 3.12 "pre" schema migrations, for the upgrade from 3.10 (#153-#157).

Dependabot moved procrastinate from 3.10.0 to 3.12.0 through the lock file. 3.11 and 3.12 ship
schema migrations, and 0002 only applies the schema of the version installed when the database is
created, so staging kept the 3.10 schema: the 3.12 worker then called functions that did not exist
and exited, and every deploy from bf8c8d0 ended in DeployContainerExitNonZero.

Procrastinate's procedure for a zero-downtime upgrade is: apply the "pre" migrations, deploy the
new code, then apply the "post" migrations once no old worker is left. This revision applies the
four pre migrations, read from the installed package so the SQL is exactly upstream's:

- 03.11.00_01_pre_fetch_job_skip_null_lock
- 03.12.00_01_pre_add_lock_mode
- 03.12.00_02_pre_retry_job_fail_on_queueing_lock_conflict
- 03.12.00_03_pre_add_todo_doing_lock_index (CREATE INDEX CONCURRENTLY, outside a transaction)

The two post migrations (03.12.00_50, 03.12.00_51) follow in a later revision, after this one has
been deployed. A database created at this version already has the 3.12 schema from 0002, so the
migrations are skipped there (detected by the lock_mode column) and only the grants run.

Sources (read 20 Dec 2026): https://procrastinate.readthedocs.io/en/stable/howto/production/migrations.html

Revision ID: 0060
Revises: 0059
"""

from importlib.resources import files

from alembic import op

from cloudoptics.platform.migration_sql import drop_index_concurrently, ensure_valid_index, run_sql

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None

PRE_IN_TRANSACTION = (
    "03.11.00_01_pre_fetch_job_skip_null_lock.sql",
    "03.12.00_01_pre_add_lock_mode.sql",
    "03.12.00_02_pre_retry_job_fail_on_queueing_lock_conflict.sql",
)
PRE_CONCURRENT = "03.12.00_03_pre_add_todo_doing_lock_index.sql"
TODO_DOING_LOCK_INDEX = "procrastinate_jobs_todo_doing_lock_idx_v1"
ID_LOCK_INDEX = "procrastinate_jobs_id_lock_idx_v1"

ALREADY_312 = """
SELECT 1 FROM information_schema.columns
WHERE table_schema = 'public' AND table_name = 'procrastinate_jobs'
  AND column_name = 'lock_mode'
"""

# Same grants as 0002: the app role uses every procrastinate table, sequence and function.
GRANTS = """
DO $$
DECLARE r record;
BEGIN
  FOR r IN SELECT tablename FROM pg_tables
           WHERE schemaname = 'public' AND tablename LIKE 'procrastinate\\_%' LOOP
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO cloudoptics_app', r.tablename);
  END LOOP;
  FOR r IN SELECT sequencename FROM pg_sequences
           WHERE schemaname = 'public' AND sequencename LIKE 'procrastinate\\_%' LOOP
    EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %I TO cloudoptics_app', r.sequencename);
  END LOOP;
  FOR r IN SELECT p.oid::regprocedure AS fn FROM pg_proc p
           JOIN pg_namespace n ON n.oid = p.pronamespace
           WHERE n.nspname = 'public' AND p.proname LIKE 'procrastinate\\_%' LOOP
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO cloudoptics_app', r.fn);
  END LOOP;
END $$;
"""

# Down: the 3.10 definitions (procrastinate 3.10.0 sql/schema.sql), then drop what 3.12 added.
RESTORE_310 = r"""
DO $$ BEGIN
  IF to_regtype('procrastinate_job_to_defer_v1') IS NULL THEN
    CREATE TYPE procrastinate_job_to_defer_v1 AS (
        queue_name character varying,
        task_name character varying,
        priority integer,
        lock text,
        queueing_lock text,
        args jsonb,
        scheduled_at timestamp with time zone
    );
  END IF;
END $$;

CREATE OR REPLACE FUNCTION procrastinate_defer_jobs_v1(
    jobs procrastinate_job_to_defer_v1[]
)
    RETURNS bigint[]
    LANGUAGE plpgsql
AS $$
DECLARE
    job_ids bigint[];
BEGIN
    WITH inserted_jobs AS (
        INSERT INTO procrastinate_jobs (queue_name, task_name, priority, lock, queueing_lock, args, scheduled_at)
        SELECT (job).queue_name,
               (job).task_name,
               (job).priority,
               (job).lock,
               (job).queueing_lock,
               (job).args,
               (job).scheduled_at
        FROM unnest(jobs) AS job
        RETURNING id
    )
    SELECT array_agg(id) FROM inserted_jobs INTO job_ids;

    RETURN job_ids;
END;
$$;

CREATE OR REPLACE FUNCTION procrastinate_defer_periodic_job_v2(
    _queue_name character varying,
    _lock character varying,
    _queueing_lock character varying,
    _task_name character varying,
    _priority integer,
    _periodic_id character varying,
    _defer_timestamp bigint,
    _args jsonb
)
    RETURNS bigint
    LANGUAGE plpgsql
AS $$
DECLARE
	_job_id bigint;
	_defer_id bigint;
BEGIN
    INSERT
        INTO procrastinate_periodic_defers (task_name, periodic_id, defer_timestamp)
        VALUES (_task_name, _periodic_id, _defer_timestamp)
        ON CONFLICT DO NOTHING
        RETURNING id into _defer_id;

    IF _defer_id IS NULL THEN
        RETURN NULL;
    END IF;

    UPDATE procrastinate_periodic_defers
        SET job_id = (
            SELECT COALESCE((
                SELECT unnest(procrastinate_defer_jobs_v1(
                    ARRAY[
                        ROW(
                            _queue_name,
                            _task_name,
                            _priority,
                            _lock,
                            _queueing_lock,
                            _args,
                            NULL::timestamptz
                        )
                    ]::procrastinate_job_to_defer_v1[]
                ))
            ), NULL)
        )
        WHERE id = _defer_id
        RETURNING job_id INTO _job_id;

    DELETE
        FROM procrastinate_periodic_defers
        USING (
            SELECT id
            FROM procrastinate_periodic_defers
            WHERE procrastinate_periodic_defers.task_name = _task_name
            AND procrastinate_periodic_defers.periodic_id = _periodic_id
            AND procrastinate_periodic_defers.defer_timestamp < _defer_timestamp
            ORDER BY id
            FOR UPDATE
        ) to_delete
        WHERE procrastinate_periodic_defers.id = to_delete.id;

    RETURN _job_id;
END;
$$;

CREATE OR REPLACE FUNCTION procrastinate_fetch_job_v2(
    target_queue_names character varying[],
    p_worker_id bigint
)
    RETURNS procrastinate_jobs
    LANGUAGE plpgsql
AS $$
DECLARE
	found_jobs procrastinate_jobs;
BEGIN
    WITH candidate AS (
        SELECT jobs.*
            FROM procrastinate_jobs AS jobs
            WHERE
                -- reject the job if its lock has earlier or higher priority jobs
                NOT EXISTS (
                    SELECT 1
                        FROM procrastinate_jobs AS other_jobs
                        WHERE
                            jobs.lock IS NOT NULL
                            AND other_jobs.lock = jobs.lock
                            AND (
                                -- job with same lock is already running
                                other_jobs.status = 'doing'
                                OR
                                -- job with same lock is waiting and has higher priority (or same priority but was queued first)
                                (
                                    other_jobs.status = 'todo'
                                    AND (
                                        other_jobs.priority > jobs.priority
                                        OR (
                                        other_jobs.priority = jobs.priority
                                        AND other_jobs.id < jobs.id
                                        )
                                    )
                                )
                            )
                )
                AND jobs.status = 'todo'
                AND (target_queue_names IS NULL OR jobs.queue_name = ANY( target_queue_names ))
                AND (jobs.scheduled_at IS NULL OR jobs.scheduled_at <= now())
            ORDER BY jobs.priority DESC, jobs.id ASC LIMIT 1
            FOR UPDATE OF jobs SKIP LOCKED
    )
    UPDATE procrastinate_jobs
        SET status = 'doing', worker_id = p_worker_id
        FROM candidate
        WHERE procrastinate_jobs.id = candidate.id
        RETURNING procrastinate_jobs.* INTO found_jobs;

 RETURN found_jobs;
END;
$$;

CREATE OR REPLACE FUNCTION procrastinate_retry_job_v2(
    job_id bigint,
    retry_at timestamp with time zone,
    new_priority integer,
    new_queue_name character varying,
    new_lock character varying
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    _job_id bigint;
    _abort_requested boolean;
    _current_status procrastinate_job_status;
BEGIN
    SELECT status, abort_requested FROM procrastinate_jobs
    WHERE id = job_id AND status IN ('doing', 'failed')
    FOR UPDATE
    INTO _current_status, _abort_requested;
    IF _current_status = 'doing' AND _abort_requested THEN
        UPDATE procrastinate_jobs
        SET status = 'failed'::procrastinate_job_status
        WHERE id = job_id AND status = 'doing'
        RETURNING id INTO _job_id;
    ELSE
        UPDATE procrastinate_jobs
        SET status = 'todo'::procrastinate_job_status,
            attempts = attempts + 1,
            scheduled_at = retry_at,
            priority = COALESCE(new_priority, priority),
            queue_name = COALESCE(new_queue_name, queue_name),
            lock = COALESCE(new_lock, lock)
        WHERE id = job_id AND status IN ('doing', 'failed')
        RETURNING id INTO _job_id;
    END IF;

    IF _job_id IS NULL THEN
        RAISE 'Job was not found or has an invalid status to retry (job id: %)', job_id;
    END IF;

END;
$$;
"""

DROP_312 = """
DROP FUNCTION IF EXISTS procrastinate_defer_periodic_job_v3(
  character varying, character varying, procrastinate_lock_mode, character varying,
  character varying, integer, character varying, bigint, jsonb);
DROP FUNCTION IF EXISTS procrastinate_defer_jobs_v2(procrastinate_job_to_defer_v2[]);
DROP TYPE IF EXISTS procrastinate_job_to_defer_v2;
ALTER TABLE procrastinate_jobs DROP COLUMN IF EXISTS lock_mode;
DROP TYPE IF EXISTS procrastinate_lock_mode;
"""

ID_LOCK_INDEX_310 = (
    "CREATE INDEX CONCURRENTLY procrastinate_jobs_id_lock_idx_v1 "
    "ON procrastinate_jobs (id, lock) WHERE status = ANY "
    "(ARRAY['todo'::procrastinate_job_status, 'doing'::procrastinate_job_status])"
)


def migration_sql(name: str) -> str:
    return files("procrastinate.sql.migrations").joinpath(name).read_text(encoding="utf-8")


def upgrade() -> None:
    # The three in-transaction files commit together, so the column says whether they ran.
    if op.get_bind().exec_driver_sql(ALREADY_312).first() is None:
        for name in PRE_IN_TRANSACTION:
            run_sql(migration_sql(name))
    # The index is checked on its own: a cancelled CONCURRENTLY build leaves it INVALID after the
    # files above have committed, and a re-run must rebuild it (upstream's file header says so).
    ensure_valid_index(TODO_DOING_LOCK_INDEX, migration_sql(PRE_CONCURRENT))
    run_sql(GRANTS)


def downgrade() -> None:
    # Any 'mutex' jobs become 'ordered' when lock_mode goes: 3.10 has only ordered locks.
    run_sql(RESTORE_310)
    run_sql(DROP_312)
    run_sql(GRANTS)
    drop_index_concurrently(TODO_DOING_LOCK_INDEX)
    ensure_valid_index(ID_LOCK_INDEX, ID_LOCK_INDEX_310)
