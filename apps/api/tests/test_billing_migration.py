"""Migration 0085 (PRD v2 4a, ADR-032) round trips as the schema owner the managed cluster has:
no superuser, no BYPASSRLS, so FORCE ROW LEVEL SECURITY binds it too.

- The three workspace tables are FORCE RLS with the tenant policy; the app role may read, add
  and change rows but not delete them (deletion is the privacy job's, as the owner).
- ``billing_event`` (the shared webhook inbox) and ``billing_task`` (the outbox of provider
  calls) have no workspace column and the app role may delete from them (the sweep forgets
  closed rows); ``billing_tombstone`` (the provider references of deleted workspaces) may only
  be read and added to.
- ``billing_checkout`` has the scheduler's read policy (the sweep finds lapsed checkouts and
  due plan changes across workspaces, review S3 and S5).
- A Paystack customer may pay for more than one workspace (one customer per email, review B1),
  and ``billing_owner`` never finds a workspace by a Paystack customer; a Stripe customer is
  still one workspace's.
- ``billing_owner`` is SECURITY DEFINER with a fixed ``search_path``, not executable by PUBLIC,
  and still finds a subscription's workspace when its owner is a plain role (the owner's
  SELECT policies).
- One open checkout per workspace (the partial UNIQUE index).
"""

from __future__ import annotations

import uuid

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from conftest import ADMIN_URL, API_DIR, _with_db
from test_drift_migration import plain_owner

REVISION = "0085"
TABLES = ("billing_account", "billing_checkout", "billing_invoice")

TENANT = (
    "INSERT INTO tenant (id, name, country_code, display_currency) VALUES (%s, 'Lagos', 'NG', "
    "'NGN')"
)
ACCOUNT = (
    "INSERT INTO billing_account (tenant_id, provider, currency, billing_interval, "
    "customer_ref, subscription_ref, plan, status) "
    "VALUES (%s, 'stripe', 'USD', 'month', 'cus_1', 'sub_1', 'starter', 'active')"
)
PAYSTACK_ACCOUNT = (
    "INSERT INTO billing_account (tenant_id, provider, currency, billing_interval, "
    "customer_ref, subscription_ref, plan, status) "
    "VALUES (%s, 'paystack', 'NGN', 'month', 'CUS_1', %s, 'starter', 'active')"
)
CHECKOUT = (
    "INSERT INTO billing_checkout (id, tenant_id, kind, provider, currency, billing_interval, "
    "plan, price_ref, amount_minor, status) "
    "VALUES (%s, %s, 'checkout', 'stripe', 'USD', 'month', 'starter', 'price_1', 100, 'open')"
)


def shape(conn: psycopg.Connection) -> tuple[object, ...]:
    """What 0085 adds: each workspace table's RLS, policies and app grants, the inbox's grants,
    the function's security and search path, and the alembic revision."""
    tables = []
    for table in TABLES:
        row = conn.execute(
            "SELECT to_regclass(%s)::text, "
            "(SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE relname = %s), "
            "(SELECT string_agg(policyname || ' ' || coalesce(qual, ''), ', ' "
            "  ORDER BY policyname) FROM pg_policies WHERE tablename = %s), "
            "(SELECT string_agg(privilege_type, ',' ORDER BY privilege_type) "
            " FROM information_schema.role_table_grants "
            " WHERE table_name = %s AND grantee = 'cloudoptics_app')",
            (f"public.{table}", table, table, table),
        ).fetchone()
        assert row is not None
        tables.append(tuple(row))
    for shared in ("billing_task", "billing_tombstone"):
        row = conn.execute(
            "SELECT to_regclass(%s)::text, "
            "(SELECT relrowsecurity FROM pg_class WHERE relname = %s), "
            "(SELECT string_agg(privilege_type, ',' ORDER BY privilege_type) "
            " FROM information_schema.role_table_grants "
            " WHERE table_name = %s AND grantee = 'cloudoptics_app')",
            (f"public.{shared}", shared, shared),
        ).fetchone()
        assert row is not None
        tables.append(tuple(row))
    row = conn.execute(
        "SELECT (SELECT string_agg(privilege_type, ',' ORDER BY privilege_type) "
        " FROM information_schema.role_table_grants "
        " WHERE table_name = 'billing_event' AND grantee = 'cloudoptics_app'), "
        "(SELECT relrowsecurity FROM pg_class WHERE relname = 'billing_event'), "
        "(SELECT prosecdef::text || ' ' || array_to_string(proconfig, ';') FROM pg_proc "
        " WHERE proname = 'billing_owner'), "
        "(SELECT has_function_privilege('public', p.oid, 'EXECUTE') FROM pg_proc p "
        " WHERE proname = 'billing_owner'), "
        "(SELECT version_num FROM alembic_version)"
    ).fetchone()
    assert row is not None
    return (*tables, *tuple(row))


def test_0085_round_trip_as_a_plain_owner() -> None:
    script = ScriptDirectory.from_config(Config(str(API_DIR / "alembic.ini")))
    assert len(script.get_heads()) == 1, script.get_heads()
    revision = script.get_revision(REVISION)
    assert revision is not None and isinstance(revision.down_revision, str)
    before = revision.down_revision
    with plain_owner(before) as (cfg, name):
        command.upgrade(cfg, REVISION)
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            up = shape(conn)
            policy = "tenant_isolation (tenant_id = app_current_tenant())"
            assert up[0] == (
                "billing_account",
                True,
                f"billing_account_owner true, {policy}",
                "INSERT,SELECT,UPDATE",
            )
            assert up[1] == (
                "billing_checkout",
                True,
                f"billing_checkout_owner true, scheduler_read app_scheduler(), {policy}",
                "INSERT,SELECT,UPDATE",
            )
            assert up[2] == ("billing_invoice", True, policy, "INSERT,SELECT,UPDATE")
            assert up[3] == ("billing_task", False, "DELETE,INSERT,SELECT,UPDATE")
            assert up[4] == ("billing_tombstone", False, "INSERT,SELECT")
            assert up[5:] == (
                "DELETE,INSERT,SELECT,UPDATE",
                False,
                "true search_path=pg_catalog, public, pg_temp",
                False,
                REVISION,
            )

            # The definer, owned by the plain role, sees through FORCE RLS to the owner.
            tenant, checkout = uuid.uuid4(), uuid.uuid4()
            conn.execute(TENANT, (tenant,))
            conn.execute(ACCOUNT, (tenant,))
            conn.execute(CHECKOUT, (checkout, tenant))
            conn.execute("SET ROLE cloudoptics_app")
            try:
                found = conn.execute(
                    "SELECT billing_owner('stripe', 'subscription', 'sub_1'), "
                    "billing_owner('stripe', 'checkout', %s), "
                    "billing_owner('paystack', 'subscription', 'sub_1'), "
                    "billing_owner('stripe', 'customer', 'cus_2')",
                    (str(checkout),),
                ).fetchone()
                assert found == (tenant, tenant, None, None)
                # Without a workspace scope the app role sees no billing rows at all.
                assert conn.execute("SELECT count(*) FROM billing_account").fetchone() == (0,)
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute("DELETE FROM billing_invoice")
            finally:
                conn.execute("RESET ROLE")
            # A second open checkout for the same workspace is refused.
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(CHECKOUT, (uuid.uuid4(), tenant))
            # One Paystack customer pays for two workspaces; a Paystack customer never names
            # a workspace. A Stripe customer is one workspace's.
            naira = [uuid.uuid4(), uuid.uuid4()]
            for n, other in enumerate(naira):
                conn.execute(TENANT, (other,))
                conn.execute(PAYSTACK_ACCOUNT, (other, f"SUB_{n}"))
            conn.execute("SET ROLE cloudoptics_app")
            try:
                assert conn.execute(
                    "SELECT billing_owner('paystack', 'customer', 'CUS_1'), "
                    "billing_owner('paystack', 'subscription', 'SUB_1')"
                ).fetchone() == (None, naira[1])
            finally:
                conn.execute("RESET ROLE")
            stripe_again = uuid.uuid4()
            conn.execute(TENANT, (stripe_again,))
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(ACCOUNT.replace("'sub_1'", "'sub_2'"), (stripe_again,))

            command.downgrade(cfg, before)
            down = shape(conn)
            assert down == (
                (None, None, None, None),
                (None, None, None, None),
                (None, None, None, None),
                (None, None, None),
                (None, None, None),
                None,
                None,
                None,
                None,
                before,
            )
            command.upgrade(cfg, REVISION)
            assert shape(conn) == up
