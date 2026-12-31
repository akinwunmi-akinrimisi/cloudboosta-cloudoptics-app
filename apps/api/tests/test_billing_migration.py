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
- The stray lookups (PR #228 review rounds 3 and 4) are definers like it, owned with the
  tables and the app role's alone: ``billing_change_for`` names at most two alike changes
  (two are not ours to choose between), and ``billing_payment_pending`` says whether a payment
  of the customer, or of a payer not known yet, could still bind a subscription.
  ``billing_payment_lapsed`` lists the checkouts that lapsed here whose payment may still
  bind one (review rounds 7 and 8): within the 72-hour window, then, while the subscription
  is younger than it, at most ``older`` of those before it, newest lapse first.
- One open checkout per workspace (the partial UNIQUE index).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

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
CHANGE = (
    "INSERT INTO billing_checkout (id, tenant_id, kind, provider, currency, billing_interval, "
    "plan, price_ref, amount_minor, status, starts_at, created_at) VALUES (%s, %s, 'change', "
    "'paystack', 'NGN', 'month', 'growth', 'PLN_g', 100, 'scheduled', '2027-01-28 07:00Z', %s)"
)
PAYMENT = (
    "INSERT INTO billing_checkout (id, tenant_id, kind, provider, currency, billing_interval, "
    "plan, price_ref, amount_minor, status, customer_ref, created_at) VALUES (%s, %s, "
    "'checkout', 'paystack', 'NGN', 'month', 'growth', 'PLN_g', 100, 'paid', 'CUS_1', "
    "'2026-12-30 09:00Z')"
)
LOOKUPS = ("billing_change_for", "billing_payment_pending", "billing_payment_lapsed")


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
            lookups(conn, naira)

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
            assert conn.execute(
                "SELECT count(*) FROM pg_proc WHERE proname = ANY(%s)", (list(LOOKUPS),)
            ).fetchone() == (0,)
            command.upgrade(cfg, REVISION)
            assert shape(conn) == up


def lookups(conn: psycopg.Connection, naira: list[uuid.UUID]) -> None:
    """The stray lookups (review rounds 3 and 4), as the app role with no workspace scope."""
    for name in LOOKUPS:
        assert conn.execute(
            "SELECT prosecdef, array_to_string(proconfig, ';'), "
            "has_function_privilege('public', p.oid, 'EXECUTE'), "
            "has_function_privilege('cloudoptics_app', p.oid, 'EXECUTE'), "
            "pg_get_userbyid(p.proowner) = (SELECT tableowner FROM pg_tables "
            "  WHERE schemaname = 'public' AND tablename = 'billing_checkout') "
            "FROM pg_proc p WHERE proname = %s",
            (name,),
        ).fetchone() == (True, "search_path=pg_catalog, public, pg_temp", False, True, True)
    # Their indexes (review round 8): partial, on predicates the queries state as constants.
    indexes = dict(
        conn.execute(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE indexname IN ('billing_checkout_lapsed', 'billing_task_ended')"
        ).fetchall()
    )
    assert indexes["billing_checkout_lapsed"].endswith(
        "USING btree (provider, price_ref, expires_at) WHERE ((kind = 'checkout'::text) "
        "AND (status = 'expired'::text) AND (subscription_ref IS NULL))"
    )
    assert indexes["billing_task_ended"].endswith(
        "USING btree (provider, ref) WHERE (kind = 'end_subscription'::text)"
    )
    # One payer's three workspaces each scheduled the same change, for the same renewal day.
    third = uuid.uuid4()
    conn.execute(TENANT, (third,))
    conn.execute(PAYSTACK_ACCOUNT, (third, "SUB_2"))
    changes = []
    for n, tenant in enumerate([*naira, third]):
        change = uuid.uuid4()
        conn.execute(CHANGE, (change, tenant, f"2026-12-30 0{n + 1}:00Z"))
        changes.append((tenant, change))
    # A payment of workspace ``third``: paid by CUS_1, its subscription not bound yet.
    payment = uuid.uuid4()
    conn.execute(PAYMENT, (payment, third))
    change_for = "SELECT * FROM billing_change_for('paystack', 'CUS_1', %s, %s, %s)"
    pending = "SELECT billing_payment_pending(%s, %s, %s, %s)"
    conn.execute("SET ROLE cloudoptics_app")
    try:
        # Two alike changes are reported as two (never one of them): at most two, the oldest.
        made = "2026-12-30 10:00Z"
        rows = conn.execute(change_for, ("PLN_g", "2027-01-28 07:00:30Z", made)).fetchall()
        assert rows == changes[:2]
        assert conn.execute(change_for, ("PLN_g", "2027-01-28 07:01Z", made)).fetchall() == []
        assert conn.execute(change_for, ("PLN_s", "2027-01-28 07:00Z", made)).fetchall() == []
        early = "2026-12-30 01:30Z"  # made before all but the first change began
        assert conn.execute(change_for, ("PLN_g", "2027-01-28 07:00Z", early)).fetchall() == [
            changes[0]
        ]
        assert (
            conn.execute(
                "SELECT * FROM billing_change_for('paystack', 'CUS_2', 'PLN_g', "
                "'2027-01-28 07:00Z', %s)",
                (made,),
            ).fetchall()
            == []
        )
        assert conn.execute(pending, ("paystack", "CUS_1", "PLN_g", made)).fetchone() == (True,)
        for case in (
            ("paystack", "CUS_2", "PLN_g", made),  # another payer's payment
            ("paystack", "CUS_1", "PLN_s", made),  # another plan
            ("paystack", "CUS_1", "PLN_g", "2026-12-30 08:59Z"),  # made before the payment
            ("stripe", "CUS_1", "PLN_g", made),
        ):
            assert conn.execute(pending, case).fetchone() == (False,), case
    finally:
        conn.execute("RESET ROLE")
    reset = (
        "UPDATE billing_checkout SET kind = 'checkout', status = 'paid', customer_ref = 'CUS_1', "
        "subscription_ref = NULL WHERE id = %s"
    )
    for update, waits in (
        # Bound: nothing to wait for.
        ("UPDATE billing_checkout SET subscription_ref = 'SUB_9' WHERE id = %s", (False, False)),
        # Not paid yet, its payer not known: any payer's subscription may be its.
        (
            "UPDATE billing_checkout SET status = 'open', customer_ref = NULL WHERE id = %s",
            (True, True),
        ),
        (
            "UPDATE billing_checkout SET status = 'expired', customer_ref = NULL WHERE id = %s",
            (False, False),
        ),
        ("UPDATE billing_checkout SET status = 'refused' WHERE id = %s", (False, False)),
        (
            "UPDATE billing_checkout SET kind = 'change', status = 'failed' WHERE id = %s",
            (False, False),
        ),
    ):
        conn.execute(reset, (payment,))
        conn.execute(update, (payment,))
        conn.execute("SET ROLE cloudoptics_app")
        try:
            got = []
            for customer in ("CUS_1", "CUS_2"):
                row = conn.execute(pending, ("paystack", customer, "PLN_g", made)).fetchone()
                assert row is not None
                got.append(row[0])
        finally:
            conn.execute("RESET ROLE")
        assert tuple(got) == waits, update
    # A checkout that lapsed here 30 minutes after it began, with no subscription yet (review
    # round 7): within the window its payment may still bind, so it is listed for Verify, with
    # the time it lapsed. One that lapsed before the window is listed while the subscription
    # was made within it (paid since, it may still bind; review round 8), at most ``older``.
    lapsed = "SELECT * FROM billing_payment_lapsed(%s, %s, %s, %s, %s, %s)"
    since = "2026-12-30 09:00Z"  # now less 72 hours
    later = "2026-12-30 09:30Z"  # the window began as it lapsed
    at = datetime(2026, 12, 30, 9, 30, tzinfo=UTC)
    conn.execute(reset, (payment,))
    conn.execute(
        "UPDATE billing_checkout SET status = 'expired', customer_ref = NULL, "
        "session_ref = 'ref_9', expires_at = '2026-12-30 09:30Z' WHERE id = %s",
        (payment,),
    )
    conn.execute("SET ROLE cloudoptics_app")
    try:
        for customer in ("CUS_1", "CUS_2"):  # its payer not known: any payer's
            assert conn.execute(
                lapsed, ("paystack", customer, "PLN_g", made, since, 20)
            ).fetchall() == [(payment, "ref_9", at)]
        # Lapsed before the window, the subscription made within it: an older one.
        assert conn.execute(lapsed, ("paystack", "CUS_1", "PLN_g", made, later, 1)).fetchall() == [
            (payment, "ref_9", at)
        ]
        for case in (
            ("paystack", "CUS_1", "PLN_g", made, later, 0),  # no older one asked for
            ("paystack", "CUS_1", "PLN_g", made, made, 20),  # the subscription before it too
            ("paystack", "CUS_1", "PLN_s", made, since, 20),  # another plan
            ("paystack", "CUS_1", "PLN_g", "2026-12-30 08:59Z", since, 20),  # made before it
            ("stripe", "CUS_1", "PLN_g", made, since, 20),
        ):
            assert conn.execute(lapsed, case).fetchall() == [], case
    finally:
        conn.execute("RESET ROLE")
    for update, found in (
        # Its payer known: only that payer's.
        ("UPDATE billing_checkout SET customer_ref = 'CUS_2' WHERE id = %s", (False, True)),
        # Its lapse time not stored: 30 minutes after it began.
        ("UPDATE billing_checkout SET expires_at = NULL WHERE id = %s", (True, True)),
        ("UPDATE billing_checkout SET subscription_ref = 'SUB_9' WHERE id = %s", (False, False)),
        ("UPDATE billing_checkout SET status = 'open' WHERE id = %s", (False, False)),
        ("UPDATE billing_checkout SET status = 'failed' WHERE id = %s", (False, False)),
        ("UPDATE billing_checkout SET session_ref = NULL WHERE id = %s", (False, False)),
    ):
        conn.execute(
            "UPDATE billing_checkout SET status = 'expired', customer_ref = NULL, "
            "subscription_ref = NULL, session_ref = 'ref_9', "
            "expires_at = '2026-12-30 09:30Z' WHERE id = %s",
            (payment,),
        )
        conn.execute(update, (payment,))
        conn.execute("SET ROLE cloudoptics_app")
        try:
            listed = tuple(
                bool(
                    conn.execute(
                        lapsed, ("paystack", customer, "PLN_g", made, since, 20)
                    ).fetchall()
                )
                for customer in ("CUS_1", "CUS_2")
            )
        finally:
            conn.execute("RESET ROLE")
        assert listed == found, update
    # Two lapsed: one within the window, one before it. Those within come first, then the
    # newest of those before it, at most ``older`` of them.
    conn.execute(
        "UPDATE billing_checkout SET status = 'expired', customer_ref = NULL, "
        "subscription_ref = NULL, session_ref = 'ref_9', "
        "expires_at = '2026-12-30 09:30Z' WHERE id = %s",
        (payment,),
    )
    earlier = uuid.uuid4()
    conn.execute(PAYMENT, (earlier, third))
    conn.execute(
        "UPDATE billing_checkout SET status = 'expired', customer_ref = NULL, "
        "session_ref = 'ref_8', created_at = '2026-12-30 08:20Z', "
        "expires_at = '2026-12-30 08:50Z' WHERE id = %s",
        (earlier,),
    )
    first = datetime(2026, 12, 30, 8, 50, tzinfo=UTC)
    conn.execute("SET ROLE cloudoptics_app")
    try:
        for since_, older, want in (
            (since, 20, [(payment, "ref_9", at), (earlier, "ref_8", first)]),
            (since, 0, [(payment, "ref_9", at)]),
            (later, 1, [(payment, "ref_9", at)]),
            (later, 2, [(payment, "ref_9", at), (earlier, "ref_8", first)]),
        ):
            got = conn.execute(lapsed, ("paystack", "CUS_1", "PLN_g", made, since_, older))
            assert got.fetchall() == want, (since_, older)
    finally:
        conn.execute("RESET ROLE")
