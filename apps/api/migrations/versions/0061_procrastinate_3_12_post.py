# ruff: noqa: E501 - RESTORE_PRE is upstream SQL, kept byte for byte.
"""Procrastinate 3.12 "post" schema migrations, now that no 3.10 code is left (after 0060).

0060 applied the pre migrations and was deployed (13d6def, 20 Dec 2026), so every API and worker
runs procrastinate 3.12. These two drop what only 3.10 code used:

- 03.12.00_50_post_add_lock_mode (the v1 defer function and type, defer_periodic_job_v2)
- 03.12.00_51_post_drop_id_lock_index (DROP INDEX CONCURRENTLY, outside a transaction)

A database still at 0059 or earlier (a new environment, or a restore of a pre-#162 backup) must
not go straight to head while 3.10 code is serving: run `alembic upgrade 0060`, deploy, then
`alembic upgrade head` (procrastinate: stop at every version that has migrations).

Source (read 20 Dec 2026): https://procrastinate.readthedocs.io/en/stable/howto/production/migrations.html

Revision ID: 0061
Revises: 0060
"""

from importlib.resources import files

from cloudoptics.platform.migration_sql import drop_index_concurrently, ensure_valid_index, run_sql

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None

POST_IN_TRANSACTION = "03.12.00_50_post_add_lock_mode.sql"
POST_CONCURRENT = "03.12.00_51_post_drop_id_lock_index.sql"
PRE_CONCURRENT = "03.12.00_03_pre_add_todo_doing_lock_index.sql"
TODO_DOING_LOCK_INDEX = "procrastinate_jobs_todo_doing_lock_idx_v1"
ID_LOCK_INDEX = "procrastinate_jobs_id_lock_idx_v1"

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

# Down: the objects as they were at 0060 (the 3.10 v1 type and function, and the
# defer_periodic_job_v2 that 03.12.00_01 defined), so 3.10 code could run again.
RESTORE_PRE = r"""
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
                SELECT unnest(procrastinate_defer_jobs_v2(
                    ARRAY[
                        ROW(
                            _queue_name,
                            _task_name,
                            _priority,
                            _lock,
                            _queueing_lock,
                            _args,
                            NULL::timestamptz,
                            'ordered'::procrastinate_lock_mode
                        )
                    ]::procrastinate_job_to_defer_v2[]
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
"""

ID_LOCK_INDEX_SQL = (
    "CREATE INDEX CONCURRENTLY procrastinate_jobs_id_lock_idx_v1 "
    "ON procrastinate_jobs (id, lock) WHERE status = ANY "
    "(ARRAY['todo'::procrastinate_job_status, 'doing'::procrastinate_job_status])"
)


def migration_sql(name: str) -> str:
    return files("procrastinate.sql.migrations").joinpath(name).read_text(encoding="utf-8")


def upgrade() -> None:
    # Never drop the old lock index unless its replacement is there and valid: a cancelled
    # build in 0060 leaves the new one INVALID, and the planner cannot use an invalid index.
    # Done first, so a timeout here leaves the database exactly at the 0060 schema.
    ensure_valid_index(TODO_DOING_LOCK_INDEX, migration_sql(PRE_CONCURRENT))
    run_sql(migration_sql(POST_IN_TRANSACTION))
    # 03.12.00_51 is a single DROP INDEX CONCURRENTLY; run with a timeout outside a transaction.
    assert "DROP INDEX CONCURRENTLY IF EXISTS " + ID_LOCK_INDEX in migration_sql(POST_CONCURRENT)
    drop_index_concurrently(ID_LOCK_INDEX)


def downgrade() -> None:
    run_sql(RESTORE_PRE)
    run_sql(GRANTS)
    ensure_valid_index(ID_LOCK_INDEX, ID_LOCK_INDEX_SQL)
