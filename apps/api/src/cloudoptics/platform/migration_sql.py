"""Run a multi-statement SQL script on the migration connection.

Uses the raw psycopg connection with no parameters, so ``%`` in DO blocks and functions is
not read as a placeholder.
"""

import re
from typing import Any

from alembic import op


def run_sql(sql: str) -> None:
    driver_connection: Any = op.get_bind().connection.driver_connection
    driver_connection.execute(sql)


def _check_identifier(name: str) -> None:
    # Index names are constants in the revisions; refuse anything that is not a plain identifier.
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", name):
        raise ValueError(f"not a plain index name: {name!r}")


def ensure_valid_index(name: str, create_sql: str, timeout: str = "5min") -> None:
    """Make sure index ``name`` exists and is valid, building it with ``create_sql`` if not.

    For CONCURRENTLY builds, which run outside the migration's transaction: a failed or
    cancelled build leaves an INVALID index behind, and re-running the CREATE then does nothing
    (IF NOT EXISTS) or fails. PostgreSQL's recovery is to drop it and build again. The timeout
    stops a build that waits behind a long transaction from hanging the deploy for ever.
    """
    _check_identifier(name)
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        # statement_timeout also bounds the build's waits on other transactions. No lock_timeout:
        # a short one fails the deploy on any busy moment, one at or above this is pointless.
        # 5 min per step keeps 0061's three steps inside the deploy workflow's 20-min poll.
        bind.exec_driver_sql(f"SET statement_timeout = '{timeout}'")
        try:
            valid = bind.exec_driver_sql(
                "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%(qualified)s)",
                {"qualified": f"public.{name}"},
            ).scalar()
            if valid is False:
                bind.exec_driver_sql(f"DROP INDEX CONCURRENTLY IF EXISTS public.{name}")
            if valid is not True:
                bind.exec_driver_sql(create_sql)
        finally:
            bind.exec_driver_sql("RESET statement_timeout")


def drop_index_concurrently(name: str, timeout: str = "5min") -> None:
    """DROP INDEX CONCURRENTLY outside the migration's transaction, with a timeout."""
    _check_identifier(name)
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        bind.exec_driver_sql(f"SET statement_timeout = '{timeout}'")
        try:
            bind.exec_driver_sql(f"DROP INDEX CONCURRENTLY IF EXISTS public.{name}")
        finally:
            bind.exec_driver_sql("RESET statement_timeout")
